import logging
import os
import threading
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)


def _trigger_edge_rewarm_request(edge_base_url: str, turf_id: str, date_str: str, secret: str) -> None:
    """
    Runs in a daemon background thread to purge/re-warm the Cloudflare Worker edge
    cache for a given turf and date without blocking booking writes.
    """
    try:
        base = edge_base_url.rstrip("/")
        if secret:
            query = urllib.parse.urlencode({"turf_id": str(turf_id), "date": str(date_str)})
            url = f"{base}/__edge/refresh?{query}"
            req = urllib.request.Request(
                url,
                method="POST",
                headers={"X-Edge-Refresh-Secret": secret, "User-Agent": "FriendsTurf-Backend/1.0"},
            )
            with urllib.request.urlopen(req, timeout=5):
                pass
            return

        # Fallback: hit the public GET slot endpoints with X-Edge-Rewarm: 1 so the
        # Worker refreshes its edge cache entry immediately if configured without a secret.
        urls = [
            f"{base}/api/turfs/{urllib.parse.quote(str(turf_id))}/availability/?date={urllib.parse.quote(str(date_str))}",
            f"{base}/api/turfs/schedule/?date={urllib.parse.quote(str(date_str))}",
        ]
        for url in urls:
            req = urllib.request.Request(
                url,
                method="GET",
                headers={"X-Edge-Rewarm": "1", "User-Agent": "FriendsTurf-Backend/1.0"},
            )
            with urllib.request.urlopen(req, timeout=5):
                pass
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        logger.debug("Edge cache re-warm skipped/failed for turf=%s date=%s: %s", turf_id, date_str, exc)


def schedule_edge_slot_rewarm(turf_id, date_obj) -> None:
    """
    Schedules a non-blocking Cloudflare Worker cache re-warm after the surrounding
    database transaction commits. Safe no-op when EDGE_API_URL is unset.
    """
    edge_url = os.getenv("EDGE_API_URL", "").strip()
    if not edge_url:
        return

    secret = os.getenv("EDGE_PURGE_SECRET", "").strip()
    turf_id_str = str(turf_id)
    date_str = str(date_obj)

    from django.db import transaction

    def _launch_thread():
        thread = threading.Thread(
            target=_trigger_edge_rewarm_request,
            args=(edge_url, turf_id_str, date_str, secret),
            daemon=True,
            name=f"edge-rewarm-{turf_id_str}-{date_str}",
        )
        thread.start()

    transaction.on_commit(_launch_thread)
