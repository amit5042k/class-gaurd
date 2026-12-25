"""Keep the database and snapshot folders from growing forever (the app runs
for weeks or months): old expression logs, alerts, audit entries and the
pictures the app made by itself are removed after their retention period.
Snapshots people took themselves are never deleted."""
import glob
import logging
import os
from datetime import datetime, timedelta

from app.config import Config

logger = logging.getLogger(__name__)

EXPRESSION_LOG_DAYS = 90
ALERT_DAYS = 365
AUDIT_DAYS = 730
MESSAGE_DAYS = 90
SNAPSHOT_DAYS = 365
AUTOMATIC_SNAPSHOTS = ("alert_*.jpg", "att_*.jpg")     # alerts, attendance


def purge_old_data(db) -> dict:
    from app.models import Alert, AuditLog, ExpressionLog, Message, VehiclePass
    now = datetime.now()
    removed = {}
    session = db.get_session()
    try:
        for model, days, name in ((ExpressionLog, EXPRESSION_LOG_DAYS, "expression logs"),
                                  (AuditLog, AUDIT_DAYS, "audit entries"),
                                  (Message, MESSAGE_DAYS, "messages")):
            n = (session.query(model).filter(model.created_at < now - timedelta(days=days))
                 .delete(synchronize_session=False))
            removed[name] = n
        old_alerts = session.query(Alert).filter(Alert.created_at < now - timedelta(days=ALERT_DAYS))
        for a in old_alerts.all():
            _remove(a.snapshot_path)
            session.delete(a)
            removed["alerts"] = removed.get("alerts", 0) + 1
        old = now - timedelta(days=max(1, int(Config.PLATE_DAYS)))
        for p in session.query(VehiclePass).filter(VehiclePass.first_seen < old).all():
            _remove(p.snapshot_path)
            session.delete(p)
            removed["vehicles"] = removed.get("vehicles", 0) + 1
        session.commit()
    except Exception:
        logger.exception("Housekeeping failed")
        session.rollback()
    finally:
        session.close()
    limit = (now - timedelta(days=SNAPSHOT_DAYS)).timestamp()
    n = 0
    for path in (p for pattern in AUTOMATIC_SNAPSHOTS
                 for p in glob.glob(os.path.join(Config.SNAPSHOTS_DIR, pattern))):
        try:
            if os.path.getmtime(path) < limit:
                os.remove(path)
                n += 1
        except OSError:
            pass
    removed["snapshots"] = n
    if any(removed.values()):
        logger.info("Housekeeping removed %s", removed)
    return removed


def _remove(path):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
