import unittest
from unittest.mock import Mock

from knowledge_query import knowledge_message, query_knowledge


class NamedDoctorQueries(unittest.TestCase):
    def test_unknown_doctor_does_not_fall_back_to_semantic_suggestions(self):
        store = Mock()
        store.documents_for_lookup.return_value = ['{"id":"business-1001","business_name":"کلینیک مهر"}']
        for text, name in (
            ("دکتر پویا بهرامی", "پویا بهرامی"),
            ("دکتر بهرامی رو دارید؟", "بهرامی"),
        ):
            with self.subTest(text=text):
                self.assertEqual(query_knowledge(store, text, 3, business_id="business-1001"), {
                    "action": "NO_MATCH", "results": [], "missing_doctor": name,
                })
        store.documents_for_lookup.assert_called_with("business-1001")
        store.nearest_documents.assert_not_called()

    def test_missing_business_preserves_no_match_response(self):
        store = Mock()
        store.documents_for_lookup.return_value = []
        self.assertEqual(query_knowledge(store, "دکتر بهرامی", 3, business_id="business-9999"), {
            "action": "NO_MATCH", "results": [],
        })
        store.nearest_documents.assert_not_called()

    def test_doctor_list_and_specialty_queries_still_use_semantic_search(self):
        store = Mock()
        store.documents_for_lookup.return_value = []
        store.nearest_documents.return_value = ([], [])
        for text in ("چه دکترهایی دارید؟", "دکتر قلب"):
            with self.subTest(text=text):
                store.nearest_documents.reset_mock()
                self.assertEqual(query_knowledge(store, text, 3, business_id="business-1001"), {
                    "action": "NO_MATCH", "results": [],
                })
                store.nearest_documents.assert_called_once()


class KnowledgePriceMessages(unittest.TestCase):
    def test_doctor_list_does_not_show_visit_fees(self):
        doctor = {
            "type": "doctor", "name": "دکتر علی محمدی", "data": {"specialty": "قلب و عروق"},
            "asset": {"services": [{"name": "ویزیت قلب", "price": [{"currency": "IRR", "amount": 3500000}]}]},
        }
        self.assertEqual(knowledge_message([doctor]), "دکتر علی محمدی، تخصص قلب و عروق")

    def test_visit_price_is_shown_only_when_requested(self):
        visit = {
            "type": "service", "name": "ویزیت قلب", "data": {},
            "asset": {"doctor_name": "دکتر علی محمدی", "price": [{"currency": "IRR", "amount": 3500000}]},
        }
        self.assertEqual(knowledge_message([visit]), "ویزیت قلب نزد دکتر علی محمدی")
        self.assertIn("۳٬۵۰۰٬۰۰۰ ریال", knowledge_message([visit], include_prices=True))
