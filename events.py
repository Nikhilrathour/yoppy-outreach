import queue
import json
import datetime

from collections import deque

# Global list of connected clients
clients = []
recent_events = deque(maxlen=25)

# Global Autopilot State Tracker
AUTOPILOT_STATE = {
    "status": "IDLE",           # "RUNNING", "RESTING", "PAUSED"
    "current_step": "Initializing engine...",
    "next_cycle_epoch": None,
    "cycle_interval_minutes": 5,
    "last_updated": None
}

def update_autopilot_state(status, current_step="Active", next_cycle_epoch=None, cycle_interval_minutes=5):
    AUTOPILOT_STATE["status"] = status
    AUTOPILOT_STATE["current_step"] = current_step
    AUTOPILOT_STATE["next_cycle_epoch"] = next_cycle_epoch
    AUTOPILOT_STATE["cycle_interval_minutes"] = cycle_interval_minutes
    AUTOPILOT_STATE["last_updated"] = datetime.datetime.now(datetime.timezone.utc).isoformat()

    # Broadcast state event to connected clients over SSE in real-time
    event_data = {
        "timestamp": datetime.datetime.now().strftime("%H:%M:%S"),
        "module": "AUTOPILOT_STATE",
        "message": f"Autopilot: {status} ({current_step})",
        "state": dict(AUTOPILOT_STATE),
        "status": "STATE_UPDATE"
    }
    json_data = json.dumps(event_data)
    for q in list(clients):
        try:
            q.put_nowait(json_data)
        except queue.Full:
            pass

def log_event(message, module="SYSTEM", status="INFO"):
    """
    Broadcasts a log event to all connected UI clients.
    status can be: 'INFO', 'SUCCESS', 'WARNING', 'ERROR', 'ACTION'
    """
    event_data = {
        "timestamp": datetime.datetime.now().strftime("%H:%M:%S"),
        "module": module,
        "message": message,
        "status": status
    }
    json_data = json.dumps(event_data)

    # Also print to standard console safely
    try:
        print(f"[{module}] {message}", flush=True)
    except Exception:
        try:
            print(f"[{module}] {message}".encode('ascii', 'replace').decode('ascii'), flush=True)
        except Exception:
            pass

    recent_events.append(json_data)
    for q in list(clients):
        try:
            q.put_nowait(json_data)
        except queue.Full:
            pass
