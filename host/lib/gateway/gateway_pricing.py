"""Pricing schedules shared by gateway metering and spend reports."""

import datetime


def deepseek_offpeak_factor(started_at):
    utc = started_at.astimezone(datetime.timezone.utc)
    # Chinese public holidays are treated as ordinary weekdays.
    if utc.weekday() < 5 and (1 <= utc.hour < 4 or 6 <= utc.hour < 10):
        return 1.0
    return 0.5


DISCOUNT_SCHEDULES = {"deepseek_offpeak": deepseek_offpeak_factor}
