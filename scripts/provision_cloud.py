from __future__ import annotations

import argparse
import datetime
import ipaddress
import json
import secrets
from pathlib import Path

from app.dispatch import DEFAULT_CENTER, UNIT_IDS


def generate_self_signed_cert(cert_path: Path, key_path: Path, hostname: str) -> None:
    """Create a local/LAN TLS certificate + key pair for internal HTTPS testing."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, hostname),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "SecVerse Edge EMS"),
    ])
    sans: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
    ]
    try:
        sans.append(x509.IPAddress(ipaddress.ip_address(hostname)))
    except ValueError:
        sans.append(x509.DNSName(hostname))

    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .sign(private_key, hashes.SHA256())
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )


def provision(out_dir: Path, *, public_host: str = "127.0.0.1", tls: bool = False) -> Path:
    """Provision unique random role tokens, AES-256-GCM relay key, and fleet template."""
    out_dir.mkdir(parents=True, exist_ok=True)
    data_key = secrets.token_hex(32)
    op_tok = secrets.token_urlsafe(32)
    fhir_tok = secrets.token_urlsafe(32)
    pdf_tok = secrets.token_urlsafe(32)
    carrier_tok = secrets.token_urlsafe(32)
    amb_tokens = {uid: secrets.token_urlsafe(32) for uid in UNIT_IDS}

    fleet = {
        "sector": {"name": "Primary EMS Sector", "lat": DEFAULT_CENTER[0], "lon": DEFAULT_CENTER[1]},
        "ambulances": [
            {"unit_id": "ALS-101", "tier": "ALS", "crew": "Paramedic / EMT-P", "lat": 17.4552, "lon": 78.3910},
            {"unit_id": "ALS-104", "tier": "ALS", "crew": "Paramedic / RN", "lat": 17.4320, "lon": 78.3620},
            {"unit_id": "BLS-202", "tier": "BLS", "crew": "2x EMT-B", "lat": 17.4640, "lon": 78.3980},
            {"unit_id": "CCT-305", "tier": "CCT", "crew": "Flight Nurse / Medic", "lat": 17.4235, "lon": 78.3985},
            {"unit_id": "ALS-118", "tier": "ALS", "crew": "Paramedic / EMT-A", "lat": 17.4410, "lon": 78.3520},
        ],
        "hospitals": [
            {"hospital_id": "HOSP-01", "name": "Medicover Hospitals Madhapur", "capability": "Level I Trauma · PCI",
             "lat": 17.4486, "lon": 78.3806, "ed_beds_free": 6, "icu_beds_free": 3, "status": "Open",
             "exchange_facility": "demo-fhir"},
            {"hospital_id": "HOSP-02", "name": "Apollo Hospitals Jubilee Hills", "capability": "Tertiary · Cardiac/Stroke",
             "lat": 17.4159, "lon": 78.4136, "ed_beds_free": 4, "icu_beds_free": 2, "status": "Open",
             "exchange_facility": "demo-fhir"},
            {"hospital_id": "HOSP-03", "name": "KIMS Hospitals Kondapur", "capability": "Level II Trauma · ED",
             "lat": 17.4658, "lon": 78.3679, "ed_beds_free": 2, "icu_beds_free": 1, "status": "Open",
             "exchange_facility": "demo-pdf"},
        ],
    }
    fleet_path = out_dir / "fleet.json"
    fleet_path.write_text(json.dumps(fleet, indent=2), encoding="utf-8")

    tls_lines: list[str] = []
    if tls:
        cert_path = out_dir / "relay-cert.pem"
        key_path = out_dir / "relay-key.pem"
        generate_self_signed_cert(cert_path, key_path, public_host.split(",")[0].strip())
        tls_lines = [
            f"SECVERSE_TLS_CERT={cert_path}",
            f"SECVERSE_TLS_KEY={key_path}",
        ]

    scheme = "https" if tls else "http"
    host_only = public_host.split(",")[0].strip()
    env_lines = [
        f"SECVERSE_RELAY_DATA_KEY={data_key}",
        f"SECVERSE_RELAY_TOKEN={op_tok}",
        f"SECVERSE_FHIR_HOSPITAL_TOKEN={fhir_tok}",
        f"SECVERSE_PDF_HOSPITAL_TOKEN={pdf_tok}",
        f"SECVERSE_CARRIER_TOKEN={carrier_tok}",
        f"SECVERSE_AMBULANCE_TOKENS={json.dumps(amb_tokens, separators=(',', ':'))}",
        f"SECVERSE_RELAY_HOST={public_host}",
        f"SECVERSE_ALLOWED_ORIGINS={scheme}://{host_only}:8765",
        "SECVERSE_PRODUCTION=1",
        f"SECVERSE_FLEET_CONFIG={fleet_path}",
        *tls_lines,
    ]
    env_path = out_dir / ".env.production"
    env_path.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    return env_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Provision fresh secrets, fleet config, and optional TLS for SecVerse Cloud Relay.")
    parser.add_argument("--out", type=Path, default=Path("deploy/runtime"), help="Output directory for generated secrets")
    parser.add_argument("--public-host", default="127.0.0.1", help="Comma-separated Host headers (domain or LAN IP)")
    parser.add_argument("--tls", action="store_true", help="Generate self-signed TLS cert & key for LAN HTTPS testing")
    args = parser.parse_args()
    env_path = provision(args.out.resolve(), public_host=args.public_host, tls=args.tls)
    print(f"Provisioned production runtime files in {env_path.parent}")
    print(f"Generated env file: {env_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
