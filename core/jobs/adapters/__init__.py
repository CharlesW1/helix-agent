from core.jobs.adapters.greenhouse import GreenhouseAdapter
from core.jobs.adapters.lever import LeverAdapter
from core.jobs.adapters.ashby import AshbyAdapter
from core.jobs.adapters.custom.google import GoogleCareersAdapter

ADAPTERS = {a.name: a for a in (GreenhouseAdapter(), LeverAdapter(), AshbyAdapter(), GoogleCareersAdapter())}


def get_adapter(name: str):
    if name not in ADAPTERS:
        raise KeyError(f"unknown adapter {name!r}; available: {sorted(ADAPTERS)}")
    return ADAPTERS[name]
