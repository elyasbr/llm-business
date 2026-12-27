"""Persist Exon conversation turns in MongoDB."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any
from zlib import crc32

from bson import BSON, ObjectId
from pymongo import ReturnDocument
from pymongo.collection import Collection
from pymongo.errors import PyMongoError
from pymongo.write_concern import WriteConcern

from knowledge_store import open_chroma_client


_CONTENT_BSON_BUDGET = 12 * 1024 * 1024


class ConversationStorageError(RuntimeError):
    """The conversation turn could not be saved."""


class ConversationStore:
    def __init__(self, collection: Collection) -> None:
        concern = WriteConcern(w="majority", j=True)
        self._collection = collection.with_options(write_concern=concern)
        self._chats = collection.database["conversations"].with_options(write_concern=concern)
        self._closures = collection.database["conversation_closures"].with_options(write_concern=concern)
        self._index_lock = Lock()
        self._indexed = False

    def start_turn(self, chat_id: str, request: dict[str, Any]) -> ObjectId:
        message = request.get("query")
        try:
            with self._index_lock:
                if not self._indexed:
                    self._collection.create_index([("chat_id", 1), ("created_at", 1), ("_id", 1)])
                    self._collection.create_index("response.request_id", sparse=True)
                    self._chats.create_index("session_ids", sparse=True)
                    self._indexed = True
            result = self._collection.insert_one({
                "chat_id": chat_id,
                "created_at": datetime.now(timezone.utc),
                "user_message": message if isinstance(message, str) else None,
                "request_json": json.dumps(request, ensure_ascii=False),
                "state": "pending",
            })
        except PyMongoError as exc:
            raise ConversationStorageError("Could not save conversation request") from exc
        return result.inserted_id

    def finish_turn(
        self, turn_id: ObjectId, status: int, response: dict[str, Any], *,
        business_id: str | None = None, session_id: str | None = None, action: str | None = None,
    ) -> None:
        try:
            turn = self._collection.find_one_and_update({"_id": turn_id}, {"$set": {
                "responded_at": datetime.now(timezone.utc),
                "http_status": int(status),
                "assistant_message": response.get("message"),
                "response": response,
                "state": "completed",
                "business_id": business_id,
                "session_id": session_id,
                "chat_action": action,
            }}, return_document=ReturnDocument.AFTER)
            if turn is None:
                raise ConversationStorageError("Conversation request disappeared before saving its response")
            self._append_turn(turn)
        except PyMongoError as exc:
            raise ConversationStorageError("Could not save conversation response") from exc

    @staticmethod
    def _messages(turn: dict[str, Any]) -> list[dict[str, Any]]:
        turn_id = str(turn["_id"])
        response = turn["response"]
        request = json.loads(turn["request_json"])
        if "patient" in request:
            action = "PROVIDE_PATIENT_DETAILS"
        elif request.get("confirmed") is True:
            action = "CONFIRM_APPOINTMENT"
        elif request.get("confirmed") is False:
            action = "DECLINE_APPOINTMENT"
        elif "booking_id" in request:
            action = "REQUEST_RESCHEDULE"
        elif "appointment" in request:
            action = "SELECT_APPOINTMENT"
        else:
            action = "QUERY"
        created_at = turn["created_at"].replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds")
        return [
            {
                "turn-id": turn_id,
                "created-at": created_at,
                "position": 0,
                "role": "user",
                "action": action,
                "message": turn.get("user_message"),
                "request_json": turn["request_json"],
            },
            {
                "turn-id": turn_id,
                "created-at": created_at,
                "position": 1,
                "role": "system",
                "action": response.get("action") or response.get("status") or "RESPONSE",
                "message": turn.get("assistant_message"),
                "http-status": turn["http_status"],
                "response": response,
            },
        ]

    def _append_turn(self, turn: dict[str, Any]) -> None:
        chat_id = turn["chat_id"]
        messages = self._messages(turn)
        business_id = turn.get("business_id")
        if not business_id:
            request = json.loads(turn["request_json"])
            supplied = request.get("business_id")
            business_id = supplied if isinstance(supplied, str) and supplied else None
        self._chats.update_one({"_id": chat_id}, {"$setOnInsert": {
            "chat-id": chat_id, "business-id": business_id, "content": [], "action": "IN_PROGRESS",
            "content_bytes": 0, "overflow": False,
        }}, upsert=True)
        if business_id:
            self._chats.update_one(
                {"_id": chat_id, "action": {"$nin": ["BOOKED", "RESCHEDULED"]}, "$or": [
                    {"business_turn": {"$exists": False}}, {"business_turn": {"$lt": turn["_id"]}},
                ]},
                {"$set": {"business-id": business_id, "business_turn": turn["_id"]}},
            )
        session_id = turn.get("session_id") or turn["response"].get("request_id")
        if session_id:
            self._chats.update_one({"_id": chat_id}, {"$addToSet": {"session_ids": session_id}})
        size = len(BSON.encode({"messages": messages})) + 32
        pending = {"_id": chat_id, "content.turn-id": {"$ne": str(turn["_id"])}, "overflow": False}
        appended = self._chats.update_one(
            {**pending, "content_bytes": {"$lte": _CONTENT_BSON_BUDGET - size}},
            {
                "$push": {"content": {"$each": messages, "$sort": {"created-at": 1, "turn-id": 1, "position": 1}}},
                "$inc": {"content_bytes": size},
            },
        )
        if not appended.matched_count:
            self._chats.update_one(
                {**pending, "content_bytes": {"$gt": _CONTENT_BSON_BUDGET - size}},
                {"$set": {"overflow": True}},
            )
        if turn.get("chat_action") == "REJECTED":
            self._chats.update_one(
                {"_id": chat_id, "action": {"$in": ["IN_PROGRESS", "NO_RESULT"]}}, {"$set": {"action": "REJECTED"}},
            )

    def get_conversation(self, chat_id: str) -> dict[str, Any] | None:
        try:
            turns = list(self._collection.find({"chat_id": chat_id, "state": "completed"})
                         .sort([("created_at", 1), ("_id", 1)]))
            summary = self._chats.find_one({"_id": chat_id})
            if not turns and summary is None:
                return None
            known = {message["turn-id"] for message in summary["content"]} if summary and not summary["overflow"] else set()
            if summary is None or not summary["overflow"]:
                missing = [turn for turn in turns if str(turn["_id"]) not in known]
                for turn in missing:
                    self._append_turn(turn)
                if missing:
                    summary = self._chats.find_one({"_id": chat_id})
            if self.close_state(chat_id) == "closed" and summary["action"] == "IN_PROGRESS":
                self._chats.update_one({"_id": chat_id, "action": "IN_PROGRESS"}, {"$set": {"action": "NO_RESULT"}})
                summary = self._chats.find_one({"_id": chat_id})
            result = {key: summary[key] for key in ("chat-id", "business-id", "action")}
            result["content"] = [message for turn in turns for message in self._messages(turn)]
            for key in ("patient", "booking"):
                if key in summary:
                    result[key] = summary[key]
            return result
        except PyMongoError as exc:
            raise ConversationStorageError("Could not read conversation export") from exc

    def record_booking(
        self, request_id: str, booking: dict[str, Any], business_id: str, patient: dict[str, Any], revision: int, *,
        chat_id: str | None = None,
    ) -> None:
        try:
            if chat_id is None:
                matches = self._collection.distinct("chat_id", {
                    "response.request_id": request_id, "state": "completed",
                }) or self._chats.distinct("_id", {"session_ids": request_id})
                if not matches:
                    return
                if len(matches) != 1:
                    raise ConversationStorageError("Booking request is linked to more than one conversation")
                chat_id = matches[0]
            if self.get_conversation(chat_id) is None:
                return
            booking_id = booking.get("booking_id") or request_id
            eligibility = [
                {"booked_appointment": {"$ne": booking_id}},
                {"booking_revision": {"$exists": False}},
                {"booking_revision": {"$lt": revision}},
            ]
            if booking["status"] == "RESCHEDULED":
                eligibility.append({"booking_revision": revision, "action": "BOOKED"})
            self._chats.update_one(
                {"_id": chat_id, "$or": eligibility},
                {"$set": {
                    "business-id": business_id,
                    "action": booking["status"],
                    "booking": booking,
                    "patient": patient,
                    "booked_appointment": booking_id,
                    "booking_revision": revision,
                }},
            )
        except PyMongoError as exc:
            raise ConversationStorageError("Could not save the booked conversation result") from exc

    def close_state(self, chat_id: str) -> str | None:
        try:
            row = self._closures.find_one({"_id": chat_id}, {"state": 1})
        except PyMongoError as exc:
            raise ConversationStorageError("Could not check conversation closure") from exc
        return row["state"] if row else None

    def begin_close(self, chat_id: str) -> bool:
        try:
            if self._collection.find_one({"chat_id": chat_id, "state": "completed"}, {"_id": 1}) is None:
                return False
            self._closures.update_one(
                {"_id": chat_id}, {"$setOnInsert": {"state": "closing", "requested_at": datetime.now(timezone.utc)}},
                upsert=True,
            )
        except PyMongoError as exc:
            raise ConversationStorageError("Could not start conversation closure") from exc
        return True

    def finish_close(self, chat_id: str) -> None:
        try:
            self._chats.update_one({"_id": chat_id, "action": "IN_PROGRESS"}, {"$set": {"action": "NO_RESULT"}})
            self._closures.update_one(
                {"_id": chat_id, "state": "closing"},
                {"$set": {"state": "closed", "closed_at": datetime.now(timezone.utc)}},
            )
        except PyMongoError as exc:
            raise ConversationStorageError("Could not finish conversation closure") from exc


class ActiveConversationChroma:
    """Keep disposable transcripts isolated from business knowledge and from other chats."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._client = None
        self._lock = Lock()

    def _open(self):
        with self._lock:
            if self._client is None:
                self._client = open_chroma_client(self._path)
            return self._client

    def save_turn(self, chat_id: str, turn_id: str, transcript: str) -> None:
        try:
            collection = self._open().get_or_create_collection(f"chat-{chat_id}", embedding_function=None)
            # A local lexical vector lets Chroma store the transcript even when the knowledge model is unavailable.
            vector = [0.0] * 256
            for token in re.findall(r"\w+", transcript.casefold()):
                vector[crc32(token.encode("utf-8")) % len(vector)] += 1.0
            collection.upsert(
                ids=[turn_id], embeddings=[vector], documents=[transcript], metadatas=[{"chat_id": chat_id}],
            )
        except Exception as exc:
            raise ConversationStorageError("Could not save active transcript in Chroma") from exc

    def delete_chat(self, chat_id: str) -> None:
        try:
            from chromadb.errors import NotFoundError

            try:
                self._open().delete_collection(f"chat-{chat_id}")
            except NotFoundError:
                pass
        except Exception as exc:
            raise ConversationStorageError("Could not remove active transcript from Chroma") from exc
