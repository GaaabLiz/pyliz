from datetime import UTC, datetime, timedelta, timezone

from pylizlib.core.data.dates import chronological_key


def test_chronological_key_orders_instants():
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    offset = timezone(timedelta(hours=2))
    assert chronological_key(stamp) == chronological_key(stamp.astimezone(offset))
    assert chronological_key(datetime.min.replace(tzinfo=offset)) == -timedelta(hours=2)
    assert chronological_key(stamp.replace(tzinfo=None)) == chronological_key(stamp.replace(tzinfo=None).astimezone())
