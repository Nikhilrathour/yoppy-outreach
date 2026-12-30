import time
import threading
from events import log_event


def _log(msg, status="INFO"):
    log_event(msg, module="AUTOPILOT", status=status)


def start_autopilot(app):
    """
    Background supervisor + worker daemon.
    The supervisor watchdog checks worker health every 20 seconds.
    If the worker thread crashes or stops for any reason, it automatically revives it.
    """
    worker_thread = None
    stop_event = threading.Event()

    def supervisor():
        nonlocal worker_thread
        _log("Autopilot Supervisor started (Watchdog Active).")
        while not stop_event.is_set():
            try:
                if worker_thread is None or not worker_thread.is_alive():
                    if worker_thread is not None:
                        _log("⚠ Autopilot worker thread stopped unexpectedly. Watchdog auto-reviving...", status="WARNING")
                    worker_thread = threading.Thread(target=worker_loop, daemon=True)
                    worker_thread.start()
            except Exception as e:
                _log(f"Autopilot Supervisor error: {e}", status="ERROR")
            time.sleep(20)

    def worker_loop():
        _log("Autopilot Worker loop initialized.")

        while not stop_event.is_set():
            sleep_time = 60
            try:
                with app.app_context():
                    from models import db, Settings, Campaign, Prospect, Email
                    from events import update_autopilot_state

                    settings = Settings.query.first()
                    if settings:
                        db.session.expunge(settings)
                    db.session.commit()

                    if not settings or not settings.autopilot_mode:
                        update_autopilot_state("PAUSED", "Automation paused by user")
                        sleep_time = 60
                    else:
                        interval = max(settings.autopilot_interval_minutes or 15, 5)
                        sleep_time = interval * 60

                        update_autopilot_state("RUNNING", "Starting automated SDR cycle...", cycle_interval_minutes=interval)
                        _log("=== Autopilot Cycle Starting ===")

                        # ── Step 1: Ensure active campaigns with unexhausted keywords exist ──
                        import json as _json
                        active_campaign_list = Campaign.query.filter_by(status='ACTIVE').all()
                        unexhausted_campaigns = []
                        for c in active_campaign_list:
                            var_idx = c.current_variation_index or 0
                            variations = []
                            if c.keyword_variations:
                                try:
                                    variations = _json.loads(c.keyword_variations)
                                except Exception:
                                    pass
                            if not variations or var_idx < len(variations):
                                unexhausted_campaigns.append(c)

                        if len(unexhausted_campaigns) == 0:
                            _log("No active campaigns with unexhausted keywords. Auto-generating fresh campaign fleet via AI Strategist...")
                            for c in active_campaign_list:
                                c.status = 'COMPLETED'
                            db.session.commit()
                            try:
                                from engines.strategist import generate_campaigns
                                count = generate_campaigns(app.app_context())
                                _log(f"AI Strategist created {count} new campaigns.")
                            except Exception as e:
                                _log(f"Failed to auto-generate campaigns: {e}", status="ERROR")
                                sleep_time = interval * 60
                                raise Exception("Campaign generation failed")

                        # ── Auto-Approve Backlog ──
                        if settings.autopilot_mode:
                            drafted = Prospect.query.filter(Prospect.status.in_(['DRAFTED', 'NEEDS_FORM_SUBMIT'])).all()
                            if drafted:
                                _log(f"Auto-approving {len(drafted)} backlogged prospects...")
                                from engines.generator import _auto_approve_prospect
                                for p in drafted:
                                    _auto_approve_prospect(p, settings)
                                db.session.commit()

                        # ── Intake Queue Size Check ──
                        # Throttling must ONLY count un-processed intake (PENDING / PENDING_FALLBACK_GENERATION),
                        # NOT already approved forms/emails awaiting dispatch (which would permanently deadlock prospecting).
                        pending_intake = Prospect.query.filter(Prospect.status.in_(['PENDING', 'PENDING_APPROVAL', 'PENDING_FALLBACK_GENERATION'])).count()
                        db.session.commit()

                        INTAKE_LIMIT = 60
                        if pending_intake >= INTAKE_LIMIT:
                            _log(f"Intake queue full ({pending_intake} pending prospects awaiting qualification). Skipping Prospector for this cycle.")
                        else:
                            # ── Step 2: Run Prospector ──
                            update_autopilot_state("RUNNING", "Prospecting candidates via Google & Maps...", cycle_interval_minutes=interval)
                            _log("Running Prospector...")
                            try:
                                from engines.prospector import run_prospector_mock
                                prospects_found = run_prospector_mock()
                                _log(f"Prospector finished. {prospects_found} new prospects created.")
                            except Exception as e:
                                _log(f"Prospector error: {e}", status="ERROR")

                        # ── Step 3: Run Generator (auto-approves when autopilot is ON) ──
                        pending_to_generate = Prospect.query.filter(Prospect.status.in_(['PENDING', 'PENDING_FALLBACK_GENERATION'])).count()
                        db.session.commit()

                        if pending_to_generate > 0:
                            update_autopilot_state("RUNNING", f"Generating personalized pitches for {pending_to_generate} prospects...", cycle_interval_minutes=interval)
                            _log("Running Generator...")
                            try:
                                from engines.generator import run_generator_gemini
                                generated = run_generator_gemini()
                                _log(f"Generator finished. Processed {generated} prospects.")
                            except Exception as e:
                                from engines.api_pool import QuotaExhaustedException
                                if isinstance(e, QuotaExhaustedException):
                                    _log("⚠ ALL GEMINI API KEYS EXHAUSTED. Entering 30-minute cooldown...", status="WARNING")
                                    sleep_time = 1800  # 30 min cooldown
                                    next_epoch = time.time() + sleep_time
                                    update_autopilot_state("RESTING", "Gemini Quota Exceeded (Cooldown 30m)", next_cycle_epoch=next_epoch, cycle_interval_minutes=30)
                                    raise Exception("Quota exhausted")
                                else:
                                    _log(f"Generator error: {e}", status="ERROR")
                        else:
                            _log("No pending prospects to generate.")

                        # ── Step 4: Run Expansion Loop (replace dead campaigns) ──
                        update_autopilot_state("RUNNING", "Analyzing campaign performance...", cycle_interval_minutes=interval)
                        _log("Running Expansion Loop...")
                        try:
                            from engines.strategist import run_expansion_loop
                            run_expansion_loop(app.app_context())
                            _log("Expansion Loop finished.")
                        except Exception as e:
                            from engines.api_pool import QuotaExhaustedException
                            if isinstance(e, QuotaExhaustedException):
                                _log("⚠ ALL GEMINI API KEYS EXHAUSTED during expansion. Entering 30-minute cooldown...", status="WARNING")
                                sleep_time = 1800
                                next_epoch = time.time() + sleep_time
                                update_autopilot_state("RESTING", "Gemini Quota Exceeded (Cooldown 30m)", next_cycle_epoch=next_epoch, cycle_interval_minutes=30)
                                raise Exception("Quota exhausted")
                            else:
                                _log(f"Expansion Loop error: {e}", status="ERROR")

                        next_epoch = time.time() + sleep_time
                        update_autopilot_state("RESTING", f"Resting between cycles ({interval}m)", next_cycle_epoch=next_epoch, cycle_interval_minutes=interval)
                        _log(f"═══ Autopilot Cycle Complete. Sleeping {interval} minutes... ═══")

            except Exception as e:
                err_str = str(e)
                if err_str not in ["Campaign generation failed", "Quota exhausted"]:
                    _log(f"Autopilot Daemon unexpected error: {e}", status="ERROR")
                    sleep_time = 120
                    next_epoch = time.time() + sleep_time
                    try:
                        from events import update_autopilot_state
                        update_autopilot_state("RESTING", "Retrying after error...", next_cycle_epoch=next_epoch)
                    except Exception:
                        pass
            finally:
                try:
                    with app.app_context():
                        from models import db
                        db.session.remove()
                except Exception:
                    pass

            # Responsive sleep outside app context so database locks remain free
            slept = 0
            while slept < sleep_time and not stop_event.is_set():
                step = min(5, sleep_time - slept)
                time.sleep(step)
                slept += step

                # Periodically check if autopilot was paused in UI (every 15 seconds)
                if slept % 15 == 0 or slept >= sleep_time:
                    try:
                        with app.app_context():
                            from models import db, Settings
                            from events import update_autopilot_state
                            s = Settings.query.first()
                            if s and not s.autopilot_mode:
                                update_autopilot_state("PAUSED", "Automation paused by user")
                                db.session.remove()
                                break
                            db.session.remove()
                    except Exception:
                        pass

    # Start the watchdog supervisor thread
    sup_thread = threading.Thread(target=supervisor, daemon=True)
    sup_thread.start()
    _log("Autopilot Supervisor initialized with Watchdog.")
