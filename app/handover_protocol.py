FACILITIES = {
    "demo-fhir": ("Demo Hospital A", "fhir"),
    "demo-pdf": ("Demo Hospital B", "pdf"),
}
IDENTIFIER_SYSTEM = "urn:secverse:synthetic-handover"
MAX_PACKET_BYTES = 4 * 1024 * 1024
DOCUMENT_STATES = {"awaiting_request", "consent_requested", "available", "retrieved", "accepted"}
