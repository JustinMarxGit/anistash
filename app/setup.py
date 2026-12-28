"""Post-install setup, shared by the web wizard and the `anistash-setup` console tool.

The installer leaves the app unconfigured. Until `setup_complete` is set, the API
only answers setup-related routes. The same functions back both front ends, so
`python -m app.setup <command>` does exactly what the wizard's buttons do.
"""

import argparse
import asyncio
import json
import re
import sys
import time

import httpx

from . import anicli, auth, config, db, locations, mediaserver, net, vault

STEPS = ["welcome", "admin", "locations", "mediaserver", "defaults", "finish"]
QUALITIES = ["best", "1080", "720", "480", "360", "worst"]
NAMINGS = ["server", "original"]
REFRESH = ["season", "episode", "off"]


class SetupError(Exception):
    pass


def state() -> dict:
    settings = db.get_settings()
    return {
        "setup_complete": bool(settings["setup_complete"]),
        "step": int(settings["setup_step"] or 0),
        "steps": STEPS,
        "has_admin": auth.has_admin(),
        "location_count": len(locations.all_locations()),
        "version": config.VERSION,
    }


def save_step(step: int) -> None:
    if 0 <= step < len(STEPS):
        db.set_settings(setup_step=step)


async def latest_release(fresh: bool = False) -> str:
    """Newest release tag on GitHub, cached for 6 hours (the API allows 60 calls/hour).
    fresh: ask GitHub now (the "Check for updates" button)."""
    now = int(time.time())
    row = db.query_one("SELECT value FROM cache WHERE key = 'github:latest' AND expires_at > ?", (now,))
    if row and not fresh:
        return json.loads(row["value"])
    try:
        resp = await net.client("github", timeout=10).get(f"https://api.github.com/repos/{config.REPO}/releases/latest",
                                                          headers={"Accept": "application/vnd.github+json"})
        tag = resp.json().get("tag_name", "") if resp.status_code == 200 else ""
    except httpx.HTTPError:
        return ""
    db.execute("INSERT OR REPLACE INTO cache (key, value, expires_at) VALUES ('github:latest', ?, ?)",
               (json.dumps(tag), now + 6 * 3600))
    return tag


def _newer(tag: str, current: str) -> bool:
    def parts(v):
        return tuple(int(x) for x in re.findall(r"\d+", v)[:3])
    try:
        return bool(tag) and parts(tag) > parts(current)
    except ValueError:
        return False


async def system_check(test_search: bool = True) -> dict:
    ffmpeg = await anicli.version("ffmpeg", "-version")
    result = {
        "ani_cli": await anicli.version(config.ANI_CLI, "-V"),
        "yt_dlp": await anicli.version("yt-dlp", "--version"),
        "ffmpeg": " ".join(ffmpeg.split()[:3]) if ffmpeg else "",
        "helper": config.helper_available(),
        "version": config.VERSION,
        "search_ok": None,
        "search_error": "",
    }
    if test_search and result["ani_cli"]:
        try:
            result["search_ok"] = len(await anicli.search("one piece")) > 0
            if not result["search_ok"]:
                result["search_error"] = "The test search returned no results."
        except anicli.AniCliError as exc:
            result["search_ok"], result["search_error"] = False, str(exc)
    return result


def save_defaults(data: dict) -> dict:
    values = {}
    if "mode" in data:
        if data["mode"] not in ("sub", "dub", "both"):
            raise SetupError("Mode must be sub, dub or both.")
        values["mode"] = data["mode"]
    if "auto_update" in data:
        values["auto_update"] = bool(data["auto_update"])
    if "both_default" in data:
        if data["both_default"] not in ("sub", "dub"):
            raise SetupError("The default audio must be sub (Japanese) or dub (English).")
        values["both_default"] = data["both_default"]
    if "quality" in data:
        if str(data["quality"]) not in QUALITIES:
            raise SetupError("Quality must be one of " + ", ".join(QUALITIES))
        values["quality"] = str(data["quality"])
    if "concurrency" in data:
        if data["concurrency"] == "auto":
            values["concurrency"] = "auto"
        else:
            try:
                concurrency = int(data["concurrency"])
            except (TypeError, ValueError):
                concurrency = 0
            if not 1 <= concurrency <= 5:
                raise SetupError("Downloads at once must be Auto or 1 to 5.")
            values["concurrency"] = concurrency
    if "naming" in data:
        if data["naming"] not in NAMINGS:
            raise SetupError("Naming must be server or original.")
        values["naming"] = data["naming"]
    if "skip_existing" in data:
        values["skip_existing"] = bool(data["skip_existing"])
    if "media_refresh" in data:
        if data["media_refresh"] not in REFRESH:
            raise SetupError("Scan timing must be season, episode or off.")
        values["media_refresh"] = data["media_refresh"]
    if "mal_client_id" in data:
        client_id = str(data["mal_client_id"] or "").strip()
        if client_id and not re.fullmatch(r"[0-9a-f]{32}", client_id):
            raise SetupError("A MyAnimeList Client ID is 32 letters and numbers (0-9, a-f).")
        values["mal_client_id"] = vault.encrypt(client_id) if client_id else ""
        db.execute("DELETE FROM cache WHERE key LIKE 'mal:%'")  # use the new ID straight away
    db.set_settings(**values)
    return public_settings()


def save_media_server(kind: str, url: str, token: str | None, library_id: str | None = None,
                      library_name: str = "") -> None:
    if kind not in mediaserver.KINDS:
        raise SetupError("Media server must be none, jellyfin or plex.")
    url = url.strip().rstrip("/")
    if kind != "none" and not url.startswith(("http://", "https://")):
        raise SetupError("The server URL must start with http:// or https://")
    if kind != db.get_setting("media_server"):
        # A library id, or accounts, from the other server type would be meaningless
        db.set_settings(media_library_id="", media_library_name="")
        db.execute("UPDATE users SET media_user_id = '', media_user_name = ''")
    values = {"media_server": kind, "media_url": url}
    if token is not None:
        values["media_token"] = vault.encrypt(token.strip())
    if library_id is not None:
        values["media_library_id"] = library_id.strip()
        values["media_library_name"] = library_name.strip()
    if kind == "none":
        values.update(media_url="", media_token="", media_library_id="", media_library_name="")
    db.set_settings(**values)
    # Also when only the address or key changed: a remembered "rejected" would outlive the fix
    db.execute("DELETE FROM cache WHERE key LIKE 'watch:%' OR key LIKE 'media-users:%'")


def public_settings() -> dict:
    """Settings safe to send to the browser (the Jellyfin key is reported as set/unset only)."""
    s = db.get_settings()
    return {
        "mode": s["mode"], "both_default": s["both_default"], "auto_update": bool(s["auto_update"]), "quality": s["quality"], "concurrency": s["concurrency"], "naming": s["naming"],
        "skip_existing": s["skip_existing"], "media_server": s["media_server"], "media_url": s["media_url"],
        "media_token_set": bool(s["media_token"]), "media_refresh": s["media_refresh"],
        "media_library_id": s["media_library_id"], "media_library_name": s["media_library_name"],
        "mal_client_id_set": bool(s["mal_client_id"]),
    }


def complete() -> None:
    if not auth.has_admin():
        raise SetupError("Create the admin account first.")
    if not locations.all_locations():
        raise SetupError("Add at least one download location first.")
    db.set_settings(setup_complete=True, setup_step=len(STEPS) - 1)


def reset() -> None:
    """Forgets all configuration. Downloaded files and mounts' data are left alone."""
    # What points at the locations goes first, or the database refuses to let go of them
    with db.tx() as conn:
        for table in ("items", "batches", "follows"):
            conn.execute(f"DELETE FROM {table}")
    for loc in locations.all_locations():
        try:
            asyncio.run(locations.remove(loc["id"]))
        except locations.LocationError:
            db.execute("DELETE FROM locations WHERE id = ?", (loc["id"],))
    with db.tx() as conn:
        for table in ("sessions", "users", "settings"):
            conn.execute(f"DELETE FROM {table}")


# Console front end -----------------------------------------------------------

def _read_secret(prompt: str) -> str:
    if sys.stdin.isatty():
        import getpass
        return getpass.getpass(prompt)
    return sys.stdin.readline().rstrip("\n")


def _print(data) -> None:
    print(json.dumps(data, indent=2) if not isinstance(data, str) else data)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.setup", description="anistash setup (used by anistash-setup)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("check")
    p = sub.add_parser("set-admin", help="password is read from stdin")
    p.add_argument("--username", required=True)
    p = sub.add_parser("reset-password", help="password is read from stdin")
    p.add_argument("--username")
    sub.add_parser("list-users")
    sub.add_parser("add-location", help="JSON on stdin, same fields as the web form")
    sub.add_parser("list-locations")
    p = sub.add_parser("list-shares", help="password is read from stdin")
    p.add_argument("--type", choices=["smb", "nfs"], required=True)
    p.add_argument("--server", required=True)
    p.add_argument("--username", default="")
    for name in ("test-location", "remove-location", "default-location"):
        sub.add_parser(name).add_argument("id", type=int)
    p = sub.add_parser("server-path", help="the folder as the media server sees it")
    p.add_argument("id", type=int)
    p.add_argument("path")
    p = sub.add_parser("set-media-server", help="API key / token is read from stdin")
    p.add_argument("--kind", choices=mediaserver.KINDS, required=True)
    p.add_argument("--url", default="")
    sub.add_parser("test-media-server")
    sub.add_parser("media-libraries")
    p = sub.add_parser("media-library", help="the only library anistash will ask the media server to scan")
    p.add_argument("library", help="library name or id")
    sub.add_parser("set-defaults", help="JSON on stdin")
    sub.add_parser("complete")
    p = sub.add_parser("reset")
    p.add_argument("--yes", action="store_true", required=True)
    args = parser.parse_args(argv)

    db.init()
    try:
        if args.cmd == "status":
            _print(state())
        elif args.cmd == "check":
            _print(asyncio.run(system_check()))
        elif args.cmd == "set-admin":
            auth.set_admin(args.username, _read_secret("Password: "))
            auth.audit("console", "admin_set", args.username)
            save_step(max(state()["step"], 2))
            _print(f"Admin account '{args.username}' saved.")
        elif args.cmd == "reset-password":
            # Without --username: the first admin, for when you're locked out of the web UI
            row = db.query_one("SELECT id, username FROM users WHERE username = ?", (args.username,)) if args.username \
                else db.query_one("SELECT id, username FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
            if not row:
                raise SetupError("No such user. Use list-users to see them, or set-admin to create an admin.")
            auth.set_password(row["id"], _read_secret("New password: "))
            # Also lift any lockout and re-enable the account
            # (a Jellyfin account goes back to its own password, or the new one would never be asked for)
            db.execute("UPDATE users SET disabled = 0, auth_source = 'local', external_id = '' WHERE id = ?", (row["id"],))
            db.execute("DELETE FROM login_attempts")  # by name and by address
            auth.audit("console", "password_reset", row["username"])
            _print(f"Password for '{row['username']}' changed and the account unlocked. All its sessions were signed out.")
        elif args.cmd == "list-users":
            for u in auth.list_users():
                flags = " (disabled)" if u["disabled"] else ""
                print(f"{u['username']}\t{u['role']}{flags}")
        elif args.cmd == "add-location":
            loc = asyncio.run(locations.create(json.load(sys.stdin)))
            _print(f"Added location {loc['id']}: {loc['name']} → {loc['path']}")
        elif args.cmd == "list-locations":
            for loc in locations.all_locations():
                info = locations.status(locations.get(loc["id"]))
                state_text = "ok" if info["mounted"] and info["writable"] else "NOT WRITABLE" if info["mounted"] else "NOT MOUNTED"
                default = " (default)" if loc["is_default"] else ""
                print(f"{loc['id']}\t{loc['name']}{default}\t{loc['type']}\t{loc['path']}\t{state_text}")
        elif args.cmd == "list-shares":
            password = _read_secret("Password: ") if args.type == "smb" and args.username else ""
            shares = asyncio.run(locations.browse({"type": args.type, "server": args.server,
                                                   "username": args.username, "password": password}))["shares"]
            prefix = f"//{args.server}/" if args.type == "smb" else f"{args.server}:"
            _print("\n".join(f"{prefix}{s['name']}" + (f"   ({s['comment']})" if s["comment"] else "") for s in shares))
        elif args.cmd == "test-location":
            info = asyncio.run(locations.test(args.id))
            free = f"{info['free_bytes'] / 1e9:.1f} GB free" if info["free_bytes"] is not None else ""
            _print(f"Location {args.id} is mounted and writable. {free}")
        elif args.cmd == "remove-location":
            asyncio.run(locations.remove(args.id))
            _print(f"Removed location {args.id}. Files on it were not touched.")
        elif args.cmd == "default-location":
            locations.set_default(args.id)
            _print(f"Location {args.id} is now the default.")
        elif args.cmd == "server-path":
            locations.get(args.id)
            db.execute("UPDATE locations SET server_path = ? WHERE id = ?", (args.path.strip(), args.id))
            _print("Saved.")
        elif args.cmd == "set-media-server":
            token = _read_secret("API key / token: ") if args.kind != "none" else ""
            save_media_server(args.kind, args.url, token)
            _print("Media server settings saved.")
        elif args.cmd == "test-media-server":
            info = asyncio.run(mediaserver.test())
            _print(f"Connected to {info['name']} ({info['kind']} {info['version']}).")
        elif args.cmd == "media-libraries":
            for lib in asyncio.run(mediaserver.libraries()):
                print(f"{lib['id']}\t{lib['name']}\t{lib['type']}\t{', '.join(lib['paths'])}")
        elif args.cmd == "media-library":
            libs = asyncio.run(mediaserver.libraries())
            match = [l for l in libs if args.library in (l["id"], l["name"])]
            if not match:
                raise SetupError("No library with that name or id. See media-libraries.")
            db.set_settings(media_library_id=match[0]["id"], media_library_name=match[0]["name"])
            _print(f"anistash will only scan the '{match[0]['name']}' library.")
        elif args.cmd == "set-defaults":
            _print(save_defaults(json.load(sys.stdin)))
        elif args.cmd == "complete":
            complete()
            _print("Setup complete.")
        elif args.cmd == "reset":
            reset()
            _print("Configuration wiped. Open the web UI or run anistash-setup to set up again.")
    except (SetupError, locations.LocationError, mediaserver.MediaServerError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
