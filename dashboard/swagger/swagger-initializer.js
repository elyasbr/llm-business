const docsPath = window.location.pathname.replace(/\/+$/, "");
const docs = {
  "/docs/assistant": { url: "/api/v1/assistant/openapi.json", title: "پاسخ متنی کلینیک سلامت" },
  "/docs/knowledge": { url: "/api/v1/knowledge/openapi.json", title: "پایگاه دانش معنایی کلینیک" },
}[docsPath];

if (docs) document.title = `Swagger UI | ${docs.title}`;

SwaggerUIBundle({
  dom_id: "#swagger-ui",
  url: docs?.url ?? "/api/v1/openapi.json",
  deepLinking: true,
  docExpansion: "list",
  defaultModelsExpandDepth: -1,
  persistAuthorization: false,
  validatorUrl: null,
});
