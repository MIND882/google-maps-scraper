"""Seeding utilities for default industry profiles and lead-scoring rules.

Keep this module import-light: ``app.seeding.seed_profiles`` is executed directly
with ``python -m app.seeding.seed_profiles``, and eager imports here would trigger
a runpy "found in sys.modules" warning. Use::

    from app.seeding.seed_profiles import seed_default_profiles
    from app.seeding.defaults import iter_profile_specs
"""
