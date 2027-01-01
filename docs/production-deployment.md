# SecVerse Edge EMS — Full-Scale Production Deployment Guide

This guide covers deploying the unified 3-role 112/911 EMS Cloud Relay (**Operator Web**, **Hospital Web**, **Windows Ambulance App** + **Telecom eCall / AML Webhook**) cleanly for municipal, hospital-network, or regional operations.

## 1. Provision Production Secrets & Fleet Configuration

Generate unique 256-bit AES-GCM keys, random bearer tokens (for Operator, FHIR Hospital, PDF Hospital, each Ambulance MDT unit, and Telecom Carrier Webhook), and your regional `fleet.json`:

```bash
python -m scripts.provision_cloud --out deploy/runtime --public-host dispatch.example.org --tls
```

Edit `deploy/runtime/fleet.json` to define:
- Your regional sector center (`lat`, `lon`)
- Your real ambulance units (`ALS`, `BLS`, `CCT`), crews, and station coordinates
- Your receiving hospitals, capabilities, bed counts, and exchange profiles (`demo-fhir` / ABDM or `demo-pdf`)

## 2. Run Cloud Relay (Bare Metal or Docker)

**Bare metal / Windows Server:**
Load variables from `deploy/runtime/.env.production` and start with WAL persistence, MPDS triage, live routing, and regional offline tile pre-caching:

```bash
python -m app.transfer_relay --bind 0.0.0.0 --port 8765 --production --live-network --prefetch-tiles --config deploy/runtime/fleet.json
```

**Docker Compose:**
```bash
cd deploy
docker compose up -d --build
```

Verify readiness probe:
```bash
curl http://127.0.0.1:8765/healthz
```

Put a reverse proxy (Nginx / Caddy / AWS ALB) in front of `:8765` terminating verified HTTPS certificates (Let's Encrypt / organizational PKI) in public cloud environments, and set `SECVERSE_ALLOWED_ORIGINS` strictly to your exact web origin(s) (never `*`).

## 3. Connect the Three Roles & Windows Ambulance App

- **Operator Web App:** `https://<host>/operator` (sign in with `SECVERSE_RELAY_TOKEN`)
- **Hospital Web App:** `https://<host>/hospital` (sign in with hospital-specific token)
- **Ambulance Desktop (Windows):** Launch SecVerse Edge on the ambulance rugged laptop/tablet with `SECVERSE_RELAY_URL=https://<host>`, unit bearer token, and `SECVERSE_NO_EMBEDDED_RELAY=1` (clinical voice charting + offline SQLite queue work continuously with zero cellular coverage and resync automatically on reconnect).

## 4. Telecom ANI/ALI / AML / Vehicle eCall Ingestion Webhook

External PSAP telephony switches, Android ELS / Apple AML gateways, or telematics eCall servers can push emergency incidents directly via `POST /api/telemetry/webhook` using `SECVERSE_CARRIER_TOKEN`:

```json
{
  "caller_phone": "+919849012345",
  "lat": 17.4486,
  "lon": 78.3806,
  "uncertainty_m": 12.5,
  "location_source": "AML / Vehicle eCall",
  "triage_protocol": "trauma",
  "conscious": true,
  "breathing": true,
  "severe_bleeding": true,
  "complaint": "Automatic crash notification · airbag deployed",
  "auto_dispatch": true
}
```
