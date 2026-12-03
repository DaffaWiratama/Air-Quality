// Copy to config.h and fill in. config.h is gitignored -- it holds the token.
#pragma once

// --- WiFi -------------------------------------------------------------------
// The ESP32 is 2.4 GHz only. A 5 GHz-only SSID will simply not appear.
#define WIFI_SSID  "your-wifi-name"
#define WIFI_PASS  "your-wifi-password"

// --- where to send ----------------------------------------------------------
// On the Oracle VPS (public IP or domain). Path matters: /api/ingest
#define INGEST_URL "http://203.0.113.10:8000/api/ingest"
// Once TLS is in front of the app, use https and port 443:
// #define INGEST_URL "https://nafas.example.com/api/ingest"

// --- this node's identity ---------------------------------------------------
// node_id must match one registered in the database (tools/seed_nodes.py).
// node_token is printed once by that script and stored hashed on the server.
#define NODE_ID    "fmipa-01"
#define NODE_TOKEN "paste-the-24-character-token-here"
