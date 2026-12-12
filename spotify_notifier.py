#!/usr/bin/env python3
"""
Spotify çalma listesi izleyici -> ntfy bildirimi.

Her çalıştığında izlenen listeleri Spotify Web API'den okur, bir önceki
çalıştırmada kaydedilen durumla karşılaştırır ve yeni eklenen her şarkı
için ntfy'ye bildirim gönderir. Yalnızca Python standart kütüphanesi kullanır.

Gerekli ortam değişkenleri (GitHub Secrets):
  SPOTIFY_CLIENT_ID
  SPOTIFY_CLIENT_SECRET
  SPOTIFY_REFRESH_TOKEN
  NTFY_TOPIC            ntfy konu adı (tahmin edilmesi zor bir şey seç)
  PLAYLISTS             Virgülle ayrılmış liste linkleri ya da ID'leri

İsteğe bağlı:
  NTFY_SERVER           Varsayılan: https://ntfy.sh
  SKIP_OWN_ADDS         "true" ise kendi eklediğin şarkılar için bildirim gelmez
  STATE_FILE            Varsayılan: state/seen.json
"""

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"


# --------------------------------------------------------------------------- #
# Yardımcılar
# --------------------------------------------------------------------------- #

def env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if isinstance(value, str):
        value = value.strip()
    if required and not value:
        sys.exit(f"HATA: {name} ortam değişkeni tanımlı değil.")
    return value


def http_json(url, method="GET", headers=None, data=None, retries=3):
    """JSON döndüren basit HTTP isteği; 429 ve 5xx için yeniden dener."""
    body = None
    if data is not None:
        if isinstance(data, (dict, list)):
            body = json.dumps(data).encode("utf-8")
            headers = {**(headers or {}), "Content-Type": "application/json"}
        elif isinstance(data, str):
            body = data.encode("utf-8")
        else:
            body = data

    for attempt in range(retries):
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries - 1:
                wait = int(e.headers.get("Retry-After", "5"))
                print(f"Hız sınırı, {wait} sn bekleniyor...")
                time.sleep(min(wait, 60))
                continue
            if 500 <= e.code < 600 and attempt < retries - 1:
                time.sleep(3 * (attempt + 1))
                continue
            detail = e.read().decode("utf-8", "replace")[:500]
            raise RuntimeError(f"{method} {url} -> HTTP {e.code}: {detail}") from None


def parse_playlist_id(value):
    """Link, URI ya da düz ID kabul eder."""
    value = value.strip()
    m = re.search(r"playlist[/:]([A-Za-z0-9]+)", value)
    return m.group(1) if m else value


# --------------------------------------------------------------------------- #
# Spotify
# --------------------------------------------------------------------------- #

def get_access_token(client_id, client_secret, refresh_token):
    auth = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    data = urllib.parse.urlencode(
        {"grant_type": "refresh_token", "refresh_token": refresh_token}
    )
    resp = http_json(
        TOKEN_URL,
        method="POST",
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data=data,
    )
    if resp.get("refresh_token") and resp["refresh_token"] != refresh_token:
        print("UYARI: Spotify yeni bir refresh token döndürdü. Eski token çalışmayı "
              "bırakırsa get_refresh_token.py'yi yeniden çalıştırıp secret'ı güncelle.")
    return resp["access_token"]


class Spotify:
    def __init__(self, token):
        self.headers = {"Authorization": f"Bearer {token}"}
        self._user_names = {}

    def get(self, path_or_url, params=None):
        url = path_or_url if path_or_url.startswith("http") else API + path_or_url
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        return http_json(url, headers=self.headers)

    def me(self):
        return self.get("/me")

    def playlist_meta(self, pid):
        return self.get(f"/playlists/{pid}", {"fields": "name,snapshot_id,owner(id,display_name)"})

    def playlist_items(self, pid):
        """Listedeki tüm öğeleri sayfa sayfa getirir."""
        out = []
        url = f"{API}/playlists/{pid}/items?limit=50"
        while url:
            page = self.get(url)
            out.extend(page.get("items") or [])
            url = page.get("next")
        return out

    def user_name(self, user_id):
        """Ekleyen kişinin görünen adı; alınamazsa kullanıcı ID'si."""
        if not user_id:
            return None
        if user_id not in self._user_names:
            try:
                self._user_names[user_id] = self.get(f"/users/{user_id}").get("display_name") or user_id
            except Exception:
                self._user_names[user_id] = user_id
        return self._user_names[user_id]


def normalize_item(entry):
    """API öğesini sade bir sözlüğe çevirir (yeni 'item' ve eski 'track' alanlarını destekler)."""
    obj = entry.get("item") or entry.get("track")
    if not obj or not obj.get("id") and not obj.get("uri"):
        return None
    images = (obj.get("album") or {}).get("images") or (obj.get("images") or [])
    artists = obj.get("artists") or []
    if not artists and obj.get("show"):
        artists = [{"name": obj["show"].get("name")}]
    obj_type = obj.get("type", "track")
    obj_id = obj.get("id") or obj.get("uri", "").split(":")[-1]
    return {
        "key": f'{obj.get("uri") or obj_id}|{entry.get("added_at") or ""}',
        "name": obj.get("name") or "(isimsiz)",
        "artists": ", ".join(a.get("name", "") for a in artists if a.get("name")),
        "url": (obj.get("external_urls") or {}).get("spotify")
               or f"https://open.spotify.com/{obj_type}/{obj_id}",
        "image": images[0]["url"] if images else None,
        "added_by": (entry.get("added_by") or {}).get("id"),
        "added_at": entry.get("added_at"),
    }


# --------------------------------------------------------------------------- #
# ntfy
# --------------------------------------------------------------------------- #

def send_ntfy(server, topic, title, message, click=None, image=None, tags=None):
    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "tags": tags or ["musical_note"],
    }
    if click:
        payload["click"] = click
        payload["actions"] = [{"action": "view", "label": "Spotify'da aç", "url": click}]
    if image:
        payload["attach"] = image
        payload["filename"] = "kapak.jpg"
    http_json(server.rstrip("/"), method="POST", data=payload)


# --------------------------------------------------------------------------- #
# Durum dosyası
# --------------------------------------------------------------------------- #

def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# Ana akış
# --------------------------------------------------------------------------- #

def check_playlist(sp, pid, state, me_id, skip_own, notify, notify_removals=True):
    meta = sp.playlist_meta(pid)
    name = meta.get("name") or pid
    snapshot = meta.get("snapshot_id")
    prev = state.get(pid)

    # Eski sürümden kalan durumda şarkı bilgileri ("info") yok; bir kez tam okuyup ekle.
    needs_info = bool(prev) and "info" not in prev

    if prev and prev.get("snapshot_id") == snapshot and not needs_info:
        print(f"[{name}] değişiklik yok.")
        return False

    entries = sp.playlist_items(pid)
    items = [x for x in (normalize_item(e) for e in entries) if x]

    if not entries and prev is None:
        print(f"[{name}] UYARI: liste boş ya da içerik okunamıyor. Spotify, geliştirici "
              "modunda yalnızca sahibi ya da ortak çalışanı olduğun listelerin içeriğini veriyor.")

    current_keys = [i["key"] for i in items]
    current_info = {i["key"]: {"name": i["name"], "artists": i["artists"], "url": i["url"]}
                    for i in items}

    def save():
        state[pid] = {"name": name, "snapshot_id": snapshot,
                      "seen": current_keys, "info": current_info}

    if prev is None:
        # İlk çalıştırma: mevcut şarkılar için bildirim gönderme, sadece kaydet.
        print(f"[{name}] ilk kez izleniyor, {len(items)} şarkı kaydedildi (bildirim yok).")
        save()
        return True

    seen = set(prev.get("seen", []))
    new_items = [i for i in items if i["key"] not in seen]
    new_items.sort(key=lambda i: i.get("added_at") or "")

    # Çıkarılan şarkılar
    current_set = set(current_keys)
    prev_info = prev.get("info") or {}
    removed = [k for k in prev.get("seen", []) if k not in current_set]
    removed_sent = 0
    if notify_removals:
        for k in removed:
            info = prev_info.get(k)
            if not info:
                # Eski durumdan kalan, adı bilinmeyen şarkı: bildirim atlanır.
                continue
            notify(
                title=f"{name}: {info['name']} çıkarıldı",
                message=info.get("artists") or info["name"],
                click=info.get("url"),
                tags=["wastebasket"],
            )
            removed_sent += 1
    if removed:
        print(f"[{name}] {len(removed)} şarkı çıkarılmış, {removed_sent} bildirim gönderildi.")

    sent = 0
    for it in new_items:
        if skip_own and me_id and it["added_by"] == me_id:
            continue
        who = sp.user_name(it["added_by"])
        lines = [it["artists"]] if it["artists"] else []
        if who:
            lines.append(f"Ekleyen: {who}")
        notify(
            title=f"{name}: {it['name']}",
            message="\n".join(lines) or it["name"],
            click=it["url"],
            image=it["image"],
        )
        sent += 1

    print(f"[{name}] {len(new_items)} yeni öğe, {sent} bildirim gönderildi.")
    save()
    return True


def main():
    client_id = env("SPOTIFY_CLIENT_ID", required=True)
    client_secret = env("SPOTIFY_CLIENT_SECRET", required=True)
    refresh_token = env("SPOTIFY_REFRESH_TOKEN", required=True)
    topic = env("NTFY_TOPIC", required=True)
    server = env("NTFY_SERVER", "https://ntfy.sh") or "https://ntfy.sh"
    playlists = [parse_playlist_id(p) for p in env("PLAYLISTS", required=True).split(",") if p.strip()]
    skip_own = (env("SKIP_OWN_ADDS", "false") or "").lower() in ("1", "true", "evet", "yes")
    state_file = env("STATE_FILE", "state/seen.json") or "state/seen.json"
    notify_removals = (env("NOTIFY_REMOVALS", "true") or "true").lower() not in ("0", "false", "hayir", "hayır", "no")

    token = get_access_token(client_id, client_secret, refresh_token)
    sp = Spotify(token)
    me_id = sp.me().get("id") if skip_own else None

    state = load_state(state_file)
    changed = False
    errors = 0

    def notify(**kw):
        send_ntfy(server, topic, **kw)

    for pid in playlists:
        try:
            changed |= check_playlist(sp, pid, state, me_id, skip_own, notify, notify_removals)
        except Exception as e:
            errors += 1
            print(f"[{pid}] HATA: {e}")

    # Artık izlenmeyen listeleri durumdan temizle
    for pid in list(state):
        if pid not in playlists:
            del state[pid]
            changed = True

    if changed:
        save_state(state_file, state)
        print("Durum kaydedildi.")

    if errors and errors == len(playlists):
        sys.exit(1)


if __name__ == "__main__":
    main()
