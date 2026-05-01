"""
app.py - Cantex Fee Bot (Final)
Runs on Railway. Acts as a CORS proxy so browser
requests to Cantex work from any domain.
"""
import os, time, json, requests, threading, hashlib
from flask import Flask, jsonify, request, Response
from flask_cors import CORS
from datetime import datetime, timezone

try:
    from ecdsa import SigningKey, SECP256k1
    from ecdsa.util import sigencode_der
    ECDSA_OK = True
except:
    ECDSA_OK = False

app = Flask(__name__)
CORS(app)  # Allow requests from any origin

API = "https://api.cantex.io"
ADMINS = {
    "CBTC":  "cbtc-network::12205af3b949a04776fc48cdcc05a060f6bda2e470632935f375d1049a8546a3b262",
    "USDCx": "decentralized-usdc-interchain-rep::12208115f1e168dd7e792320be9c4ca720c751a02a3053c7606e1c1cd3dad9bf60ef",
    "CC":    "DSO::1220b1431ef217342db44d516bb9befde802be7d8899637d290895fa58880f19accc",
    "cETH":  "rails-cethMain-1::12200350ba6e96e3b701c3048b5aa013a8c1c08833e8ebf54339cff581055c29003a",
    "HANDL": "handl-issuer::12207ac147ad3e95894e7a507da3f04a819e8996f0bdf31c084ab3b77e51746b03cf",
}

# ── State ─────────────────────────────────────
state = {
    "running": False,
    "rules": {},
    "current_fee": None,
    "log": [],
    "trades": [],
    "session_start": None,
    "intent_key": "",
    "configured": False,
}
_lock = threading.Lock()
_thread = None

def log_event(msg, kind="info"):
    entry = {"time": datetime.now(timezone.utc).strftime("%H:%M:%S"), "msg": msg, "kind": kind}
    with _lock:
        state["log"].insert(0, entry)
        if len(state["log"]) > 100: state["log"].pop()
    print(f"[{entry['time']}] {msg}")

def sign_digest(hex_digest, intent_key_hex):
    if not ECDSA_OK:
        log_event("ecdsa not installed", "error")
        return None
    try:
        sk = SigningKey.from_string(bytes.fromhex(intent_key_hex), curve=SECP256k1)
        sig = sk.sign_digest(bytes.fromhex(hex_digest), sigencode=sigencode_der)
        return sig.hex()
    except Exception as e:
        log_event(f"Sign error: {e}", "error")
        return None

def cantex_post(path, body):
    headers = {
        "Content-Type": "application/json",
        "Origin": "https://www.cantex.io",
        "Referer": "https://www.cantex.io/",
        "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Mobile Safari/537.36",
    }
    r = requests.post(f"{API}{path}", json=body, headers=headers, timeout=15)
    r.raise_for_status()
    return r.json()

def get_fee():
    q = cantex_post("/v2/pools/quote", {
        "sellInstrumentId": "CBTC", "sellInstrumentAdmin": ADMINS["CBTC"],
        "sellAmount": "0.000001",
        "buyInstrumentId": "USDCx", "buyInstrumentAdmin": ADMINS["USDCx"],
    })
    return float(q["fees"]["network_fee"]["amount"])

def do_swap(sell, amount, buy, intent_key):
    built = cantex_post("/v1/intent/build/pool/swap", {
        "sellInstrumentId": sell, "sellInstrumentAdmin": ADMINS[sell],
        "sellAmount": str(amount),
        "buyInstrumentId": buy, "buyInstrumentAdmin": ADMINS[buy],
    })
    sig = sign_digest(built["intent"]["digest"], intent_key)
    if not sig: return None
    result = cantex_post("/v1/intent/submit", {
        "id": built["id"],
        "intentTradingKeySignature": sig,
    })
    return result if result.get("verify") else None

def _bot_loop():
    log_event("Bot started · watching CC fee every 15s", "info")
    while state["running"]:
        try:
            fee = get_fee()
            with _lock:
                state["current_fee"] = fee
            log_event(f"CC fee: {fee:.4f} CC", "info")

            with _lock:
                rules_snap = {k: dict(v) for k, v in state["rules"].items()}
                intent_key = state["intent_key"]

            for rule_id, rule in rules_snap.items():
                if not rule.get("enabled"): continue
                if fee <= rule["target_fee"]:
                    log_event(f"Fee {fee:.4f} ≤ {rule['target_fee']} · swapping {rule['amount']} {rule['sell']} → {rule['buy']}", "warn")
                    try:
                        result = do_swap(rule["sell"], rule["amount"], rule["buy"], intent_key)
                        if result:
                            trade = {
                                "time": datetime.now(timezone.utc).strftime("%H:%M:%S"),
                                "sell": f"{rule['amount']} {rule['sell']}",
                                "buy": rule["buy"],
                                "fee": fee,
                                "id": result["id"][:14] + "..."
                            }
                            with _lock:
                                state["trades"].insert(0, trade)
                                if len(state["trades"]) > 50: state["trades"].pop()
                                state["rules"][rule_id]["executions"] = state["rules"][rule_id].get("executions", 0) + 1
                                state["rules"][rule_id]["last_triggered"] = trade["time"]
                                if rule.get("one_shot"): state["rules"][rule_id]["enabled"] = False
                            log_event(f"✓ Swap done · {trade['sell']} → {trade['buy']}", "success")
                    except Exception as e:
                        log_event(f"Swap error: {e}", "error")
                else:
                    log_event(f"Fee {fee:.4f} > {rule['target_fee']} · waiting...", "info")
        except Exception as e:
            log_event(f"Error: {e}", "error")
        time.sleep(15)
    log_event("Bot stopped", "warn")

# ── Routes ────────────────────────────────────
@app.route("/")
def index():
    return open("index.html").read()

@app.route("/api/configure", methods=["POST"])
def configure():
    data = request.get_json()
    ik = data.get("intent_key", "").strip()
    with _lock:
        state["intent_key"] = ik
        state["configured"] = bool(ik)
    return jsonify({"ok": state["configured"]})

@app.route("/api/start", methods=["POST"])
def start():
    global _thread
    if not state["configured"]:
        return jsonify({"ok": False, "error": "Enter your Intent Trading Key first"})
    if state["running"]:
        return jsonify({"ok": True})
    state["running"] = True
    state["session_start"] = datetime.now(timezone.utc).isoformat()
    _thread = threading.Thread(target=_bot_loop, daemon=True)
    _thread.start()
    return jsonify({"ok": True})

@app.route("/api/stop", methods=["POST"])
def stop():
    state["running"] = False
    return jsonify({"ok": True})

@app.route("/api/state")
def get_state():
    with _lock:
        return jsonify({
            "running": state["running"],
            "configured": state["configured"],
            "current_fee": state["current_fee"],
            "log": list(state["log"][:30]),
            "trades": list(state["trades"][:20]),
            "session_start": state["session_start"],
            "rules": {k: dict(v) for k, v in state["rules"].items()},
            "ecdsa_ok": ECDSA_OK,
        })

@app.route("/api/rule", methods=["POST"])
def add_rule():
    rule = request.get_json()
    rule.setdefault("executions", 0)
    rule.setdefault("last_triggered", None)
    with _lock:
        state["rules"][rule["id"]] = rule
    log_event(f"Rule: {rule['sell']}→{rule['buy']} when fee ≤ {rule['target_fee']} CC", "info")
    return jsonify({"ok": True})

@app.route("/api/rule/<rule_id>", methods=["PATCH"])
def update_rule(rule_id):
    with _lock:
        if rule_id in state["rules"]:
            state["rules"][rule_id].update(request.get_json())
    return jsonify({"ok": True})

@app.route("/api/rule/<rule_id>", methods=["DELETE"])
def delete_rule(rule_id):
    with _lock:
        state["rules"].pop(rule_id, None)
    return jsonify({"ok": True})

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"\n  Cantex Bot → http://localhost:{port}\n")
    app.run(host="0.0.0.0", port=port)
