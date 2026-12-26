const sampleSession = "0123456789abcdef0123456789abcdef";
const conversationPaths = new Set(["/api/v1/knowledge/query", "/api/v1/reservation/turn", "/api/v1/reservation/reschedule"]);
const bookingPath = "/api/v1/reservation/bookings";
let latestReservationSession;

function isLocalConversation(resource) {
  const url = new URL(resource, window.location.href);
  return url.origin === window.location.origin && conversationPaths.has(url.pathname);
}

const ui = SwaggerUIBundle({
  dom_id: "#swagger-ui",
  url: "/api/v1/knowledge/openapi.json",
  deepLinking: true,
  docExpansion: "list",
  defaultModelsExpandDepth: -1,
  persistAuthorization: false,
  validatorUrl: null,
  onComplete() {
    const isLoopback = ["127.0.0.1", "localhost", "[::1]"].includes(window.location.hostname);
    if (isLoopback && ui.specSelectors.specJson().get("x-local-patient-demo") === true) {
      ui.preauthorizeApiKey("PatientApiKeyAuth", "clinic-patient-demo-key");
    }
  },
  requestInterceptor(request) {
    const url = new URL(request.url, window.location.href);
    const isBooking = url.origin === window.location.origin && url.pathname === bookingPath;
    if (request.method?.toUpperCase() !== "POST" || (!isBooking && !isLocalConversation(request.url)) || typeof request.body !== "string") {
      return request;
    }
    let body;
    try {
      body = JSON.parse(request.body);
    } catch {
      return request;
    }
    if (isBooking) {
      if (body?.request_id === sampleSession && latestReservationSession) {
        request.body = JSON.stringify({ ...body, request_id: latestReservationSession });
      }
      return request;
    }
    if (body?.booking_id === sampleSession && latestReservationSession) {
      request.body = JSON.stringify({ ...body, booking_id: latestReservationSession });
      return request;
    }
    if (body?.session_id === sampleSession && latestReservationSession) {
      request.body = JSON.stringify({ ...body, session_id: latestReservationSession });
    } else if (body && !body.session_id) {
      latestReservationSession = undefined;
    }
    return request;
  },
  responseInterceptor(response) {
    if (response.url && isLocalConversation(response.url)) {
      const session = response.headers?.["x-reservation-session"];
      if (/^[a-f0-9]{32}$/.test(session)) {
        latestReservationSession = session;
      }
    }
    return response;
  },
});
