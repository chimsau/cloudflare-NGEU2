"""
app.py
NiceGUI web front-end for Cloudflare Email Routing
Features:
- Input Cloudflare Email + Global API Key (saved in-memory for the server session)
- Input Destination email
- Input multiple domains (one per line or comma separated)
- For each domain: create zone (if missing), enable email routing DNS (or manual MX/TXT), create destination if needed,
  set catch-all forwarding rule, save mapping to forwarding_map.json
- Shows table of domain / nameservers / forward_to / status, and a log area
- Runs on 0.0.0.0:$PORT (Railway compatible)
"""
import os
import json
import time
import threading
import re
from typing import List, Tuple

import requests
from nicegui import ui

# ---------- Config ----------
CLOUDFLARE_API = "https://api.cloudflare.com/client/v4"
FORWARD_MAP_FILE = "forwarding_map.json"
CLOUDFLARE_MX = [
    ("route1.mx.cloudflare.net", 12),
    ("route2.mx.cloudflare.net", 36),
    ("route3.mx.cloudflare.net", 99),
]
SPF_TXT = "v=spf1 include:_spf.mx.cloudflare.net ~all"

# In-memory stored credentials for the running server session
SESSION = {"email": "", "api_key": ""}

# ---------- Persistence ----------
def load_forward_map() -> dict:
    if os.path.exists(FORWARD_MAP_FILE):
        try:
            with open(FORWARD_MAP_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_forward_map(mapping: dict) -> bool:
    try:
        with open(FORWARD_MAP_FILE, "w", encoding="utf-8") as f:
            json.dump(mapping, f, indent=2, ensure_ascii=False)
        return True
    except Exception:
        return False

def save_forward_map_item(domain: str, dest: str) -> bool:
    m = load_forward_map()
    m[domain] = dest
    return save_forward_map(m)

# ---------- Cloudflare helpers ----------
class CFHelper:
    def __init__(self, email: str, api_key: str):
        self.email = email
        self.api_key = api_key

    def headers(self):
        return {
            "X-Auth-Email": self.email,
            "X-Auth-Key": self.api_key,
            "Content-Type": "application/json"
        }

    def get_zone(self, domain: str) -> dict:
        try:
            r = requests.get(f"{CLOUDFLARE_API}/zones?name={domain}", headers=self.headers(), timeout=20)
            return r.json()
        except Exception as e:
            return {"success": False, "errors": [str(e)]}

    def create_zone(self, domain: str) -> dict:
        try:
            payload = {"name": domain, "jump_start": False}
            r = requests.post(f"{CLOUDFLARE_API}/zones", headers=self.headers(), json=payload, timeout=25)
            return r.json()
        except Exception as e:
            return {"success": False, "errors": [str(e)]}

    def enable_email_routing_dns(self, zone_id: str) -> bool:
        try:
            r = requests.post(f"{CLOUDFLARE_API}/zones/{zone_id}/email/routing/dns", headers=self.headers(), timeout=20)
            data = r.json()
            return bool(data.get("success"))
        except Exception:
            return False

    def list_dns_records(self, zone_id: str) -> List[dict]:
        try:
            r = requests.get(f"{CLOUDFLARE_API}/zones/{zone_id}/dns_records", headers=self.headers(), timeout=20)
            data = r.json()
            if data.get("success"):
                return data.get("result", [])
            return []
        except Exception:
            return []

    def delete_dns_record(self, zone_id: str, record_id: str):
        try:
            requests.delete(f"{CLOUDFLARE_API}/zones/{zone_id}/dns_records/{record_id}", headers=self.headers(), timeout=12)
        except Exception:
            pass

    def add_mx_txt_manual(self, zone_id: str, domain: str):
        for host, prio in CLOUDFLARE_MX:
            payload = {"type":"MX","name":domain,"content":host,"priority":prio,"ttl":3600,"proxied":False}
            try:
                requests.post(f"{CLOUDFLARE_API}/zones/{zone_id}/dns_records", headers=self.headers(), json=payload, timeout=12)
            except Exception:
                pass
        try:
            requests.post(f"{CLOUDFLARE_API}/zones/{zone_id}/dns_records", headers=self.headers(), json={
                "type":"TXT","name":domain,"content":SPF_TXT,"ttl":3600
            }, timeout=12)
        except Exception:
            pass

    def list_account_destinations(self, account_id: str) -> List[dict]:
        try:
            r = requests.get(f"{CLOUDFLARE_API}/accounts/{account_id}/email/routing/addresses", headers=self.headers(), timeout=15)
            data = r.json()
            if data.get("success"):
                return data.get("result", [])
            return []
        except Exception:
            return []

    def create_destination(self, account_id: str, dest_email: str) -> dict:
        try:
            payload = {"email": dest_email}
            r = requests.post(f"{CLOUDFLARE_API}/accounts/{account_id}/email/routing/addresses", headers=self.headers(), json=payload, timeout=15)
            return r.json()
        except Exception as e:
            return {"success": False, "errors":[str(e)]}

    def set_catchall_rule(self, zone_id: str, dest_email: str) -> dict:
        try:
            payload = {
                "actions": [{"type": "forward", "value": [dest_email]}],
                "enabled": True,
                "matchers": [{"type": "all"}],
                "name": f"Forward all to {dest_email}"
            }
            r = requests.put(f"{CLOUDFLARE_API}/zones/{zone_id}/email/routing/rules/catch_all", headers=self.headers(), json=payload, timeout=15)
            return r.json()
        except Exception as e:
            return {"success": False, "errors":[str(e)]}

    def get_nameservers(self, zone_id: str) -> Tuple[str,str]:
        try:
            r = requests.get(f"{CLOUDFLARE_API}/zones/{zone_id}", headers=self.headers(), timeout=12)
            data = r.json()
            if data.get("success"):
                ns = data["result"].get("name_servers", [])
                ns1 = ns[0] if len(ns) > 0 else ""
                ns2 = ns[1] if len(ns) > 1 else ""
                return ns1, ns2
        except Exception:
            pass
        return "", ""

# ---------- Worker (runs in thread) ----------
def worker(domains: List[str], email: str, api_key: str, dest_email: str, table, log_box):
    cf = CFHelper(email, api_key)
    for domain in domains:
        domain = domain.strip()
        if not domain:
            continue
        log_box.add_message(f"🔄 Processing {domain} ...")
        z = cf.get_zone(domain)
        zone_id = ""
        account_id = ""
        if z and z.get("success") and z.get("result"):
            zone_id = z["result"][0]["id"]
            account_id = z["result"][0]["account"]["id"]
            log_box.add_message(f"ℹ Found zone {zone_id} for {domain}")
        else:
            log_box.add_message(f"➕ Creating zone for {domain} ...")
            c = cf.create_zone(domain)
            if c and c.get("success"):
                zone_id = c["result"]["id"]
                account_id = c["result"]["account"]["id"]
                log_box.add_message(f"✅ Zone created: {zone_id}")
                time.sleep(1.0)
            else:
                log_box.add_message(f"❌ Failed to create zone for {domain}: {c.get('errors') if c else 'no response'}")
                table.add_row({"domain": domain, "ns1": "", "ns2": "", "forward_to": dest_email, "status": "Zone create failed"})
                continue

        enabled = cf.enable_email_routing_dns(zone_id)
        if not enabled:
            log_box.add_message("⚠ enable_email_routing_dns failed -> resetting MX/TXT manually")
            recs = cf.list_dns_records(zone_id)
            for rec in recs:
                if rec.get("type") in ("MX","TXT") and rec.get("name") in (domain, f"{domain}"):
                    cf.delete_dns_record(zone_id, rec.get("id"))
                    log_box.add_message(f"🔴 Deleted record id {rec.get('id')} ({rec.get('type')})")
            cf.add_mx_txt_manual(zone_id, domain)

        if account_id:
            dests = cf.list_account_destinations(account_id)
            found = None
            for d in dests:
                if d.get("email","").lower() == dest_email.lower():
                    found = d
                    break
            if found:
                log_box.add_message(f"ℹ Destination {dest_email} already exists")
            else:
                log_box.add_message(f"➕ Creating destination {dest_email} (verification email will be sent)")
                out = cf.create_destination(account_id, dest_email)
                if out.get("success"):
                    log_box.add_message(f"✅ Destination created (verification email sent): {dest_email}")
                else:
                    log_box.add_message(f"⚠ create_destination response: {out.get('errors')}")

        log_box.add_message(f"🔁 Setting catch-all for {domain} -> {dest_email}")
        rule_resp = cf.set_catchall_rule(zone_id, dest_email)
        if rule_resp.get("success") or rule_resp.get("result"):
            log_box.add_message(f"✅ Catch-all rule set for {domain}")
        else:
            log_box.add_message(f"⚠ set_catchall_rule response: {rule_resp.get('errors')}")

        save_forward_map_item(domain, dest_email)
        ns1, ns2 = cf.get_nameservers(zone_id)
        table.add_row({"domain": domain, "ns1": ns1, "ns2": ns2, "forward_to": dest_email, "status": "OK"})
        log_box.add_message(f"✅ {domain} done. NS: {ns1}, {ns2}")

    log_box.add_message("🎉 All tasks finished")

# ---------- UI helpers ----------
class LogBox:
    def __init__(self, ui_element):
        self.ui_el = ui_element

    def add_message(self, text: str):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            self.ui_el.add(text, tag="p")
        except Exception:
            # fallback: append to plain text via javascript
            ui.run_javascript(f"document.getElementById('logarea').innerText += '\\n[{ts}] {text}';")

# ---------- Build UI (single page) ----------
ui.run_javascript("document.body.style.backgroundColor = '#0f1113';")

with ui.row().style("width:100%;padding:12px;gap:20px;"):
    with ui.column().style("width:420px;gap:8px;"):
        ui.label("📧 Cloudflare Email Routing Manager (Web) ").style("font-size:18px;color:#e6eef3;")
        email_input = ui.input("Cloudflare Email (X-Auth-Email)").style("width:100%")
        api_input = ui.input("API Key (X-Auth-Key)").props("type='password'").style("width:100%")
        dest_input = ui.input("Destination Email (mail_receive)").style("width:100%")
        ui.label("Domains (one per line)").style("color:#cfd8dc;")
        domains_area = ui.textarea().style("height:220px;width:100%")
        with ui.row():
            add_btn = ui.button("Add Domain(s) & Configure").style("background:#16a085;color:#fff;padding:8px 12px;border-radius:6px;")
            refresh_btn = ui.button("Refresh Forwarding List").style("background:#2b6cff;color:#fff;padding:8px 12px;border-radius:6px;")
    with ui.column().style("flex:1;gap:8px;"):
        ui.label("Status Table").style("font-size:16px;color:#e6eef3;")
        status_table = ui.table([], columns=[
            {"name":"domain","label":"Domain"},
            {"name":"ns1","label":"Nameserver 1"},
            {"name":"ns2","label":"Nameserver 2"},
            {"name":"forward_to","label":"Forward To"},
            {"name":"status","label":"Status"},
        ]).props("row-key=domain").style("width:100%")
        ui.label("Log").style("font-size:14px;color:#e6eef3;margin-top:6px;")
        log_el = ui.markdown("", id="logarea").style("background:#0b0c0d;color:#e8eef1;padding:8px;border-radius:6px;height:320px;overflow:auto;white-space:pre-wrap;")

# wire UI components
log_box = LogBox(log_el)
status_table.add_row = lambda row: status_table.update([row], append=True)

def on_refresh():
    # rebuild table from forwarding_map.json
    m = load_forward_map()
    rows = []
    for d, dest in m.items():
        rows.append({"domain": d, "ns1": "", "ns2": "", "forward_to": dest, "status": "Configured (local)"})
    status_table.update(rows)

def start_threaded_run():
    email = email_input.value.strip()
    api = api_input.value.strip()
    dest = dest_input.value.strip()
    domains_raw = domains_area.value.strip()
    domains = [d.strip() for d in re.split(r'[,\n]+', domains_raw) if d.strip()]
    if not (email and api and dest and domains):
        ui.notify("Missing Email / API Key / Destination / Domains", color="red")
        return
    SESSION["email"] = email
    SESSION["api_key"] = api
    status_table.update([])  # clear table
    # clear log
    ui.run_javascript("document.getElementById('logarea').innerText = '';", respond=False)
    t = threading.Thread(target=worker, args=(domains, email, api, dest, status_table, log_box), daemon=True)
    t.start()

add_btn.on("click", lambda *_: start_threaded_run())
refresh_btn.on("click", lambda *_: on_refresh())

# show previous map on startup
on_refresh()

# ---------- run ----------
if __name__ in {"__main__", "__mp_main__"}:
    port = int(os.environ.get("PORT", 8080))
    ui.run(dark=True, reload=False, host="0.0.0.0", port=port)
