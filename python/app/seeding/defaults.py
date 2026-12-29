"""Declarative specifications for global (workspace_id=NULL) industry profiles.

These specs drive an idempotent seed command (``app.seeding.seed_profiles``).
They map common Google Maps business categories to industry profiles and attach
transparent, explainable scoring weights (0-100 lead-priority score).

No business data, contact details, or scores are fabricated here: these are only
the *rules*. Actual classifications and scores are computed at run time from
real, ingested businesses.
"""

from dataclasses import dataclass, field

from app.scoring.engine import DEFAULT_WEIGHTS


@dataclass(frozen=True, slots=True)
class CategoryRule:
    """A Google-Maps category substring match with a confidence weight."""

    value: str
    weight: float
    sub_industry: str | None = None


@dataclass(frozen=True, slots=True)
class KeywordRule:
    """A free-text keyword match against the business's searchable text."""

    value: str
    weight: float
    sub_industry: str | None = None


@dataclass(slots=True)
class ProfileSpec:
    name: str
    slug: str
    description: str
    version: int = 1
    categories: tuple[CategoryRule, ...] = ()
    keywords: tuple[KeywordRule, ...] = ()
    scoring_weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_WEIGHTS)
    )


# Sensible global profiles covering common lead-intelligence target verticals.
PROFILE_SPECS: list[ProfileSpec] = [
    ProfileSpec(
        name="Loans & Mortgage",
        slug="loans",
        description=(
            "Banks, non-banking financial companies, mortgage brokers and "
            "lending businesses seeking borrowers."
        ),
        categories=(
            CategoryRule("loan", 1.0, "Loan & Mortgage"),
            CategoryRule("mortgage", 1.0, "Mortgage Broker"),
            CategoryRule("lending", 0.8, "Lending"),
            CategoryRule("credit union", 0.6, None),
            CategoryRule("pawn", 0.4, None),
        ),
    ),
    ProfileSpec(
        name="Insurance",
        slug="insurance",
        description="Insurance agencies, brokers and carriers across lines of business.",
        categories=(
            CategoryRule("insurance", 1.0, "Insurance Agency"),
            CategoryRule("insurer", 0.8, None),
            CategoryRule("assurance", 0.6, None),
        ),
    ),
    ProfileSpec(
        name="Real Estate",
        slug="real_estate",
        description="Real estate agencies, brokers, property dealers and realtors.",
        categories=(
            CategoryRule("real estate", 1.0, "Real Estate Agency"),
            CategoryRule("realtor", 0.9, None),
            CategoryRule("realty", 0.9, None),
            CategoryRule("property", 0.8, "Property"),
        ),
    ),
    ProfileSpec(
        name="Legal Services",
        slug="legal",
        description="Law firms, lawyers, attorneys, notaries and legal advisors.",
        categories=(
            CategoryRule("law firm", 1.0, "Law Firm"),
            CategoryRule("lawyer", 0.9, None),
            CategoryRule("attorney", 0.9, None),
            CategoryRule("legal", 0.8, "Legal"),
            CategoryRule("notary", 0.6, "Notary"),
        ),
    ),
    ProfileSpec(
        name="Home Services",
        slug="home_services",
        description=(
            "HVAC, plumbing, roofing, electrical, remodeling and other "
            "home-improvement contractors."
        ),
        categories=(
            CategoryRule("hvac", 1.0, "HVAC"),
            CategoryRule("plumb", 0.9, "Plumbing"),
            CategoryRule("roof", 0.9, "Roofing"),
            CategoryRule("electrician", 0.9, None),
            CategoryRule("contractor", 0.8, "Contractor"),
            CategoryRule("remodel", 0.8, "Remodeling"),
            CategoryRule("renovation", 0.8, None),
            CategoryRule("handyman", 0.8, None),
        ),
    ),
    ProfileSpec(
        name="Automotive",
        slug="automotive",
        description="Car and motorcycle dealers, auto-repair shops and service centers.",
        categories=(
            CategoryRule("car dealer", 1.0, "Car Dealer"),
            CategoryRule("motorcycle dealer", 0.9, None),
            CategoryRule("mechanic", 0.9, "Auto Repair"),
            CategoryRule("auto", 0.8, "Auto"),
            CategoryRule("vehicle", 0.7, None),
            CategoryRule("tire", 0.7, None),
        ),
    ),
    ProfileSpec(
        name="Healthcare & Dental",
        slug="healthcare",
        description="Clinics, dentists, physicians, hospitals and veterinary practices.",
        categories=(
            CategoryRule("dentist", 1.0, "Dental"),
            CategoryRule("dental", 1.0, None),
            CategoryRule("physician", 0.9, "Physician"),
            CategoryRule("medical", 0.8, "Medical"),
            CategoryRule("clinic", 0.8, "Clinic"),
            CategoryRule("hospital", 0.8, None),
            CategoryRule("chiropract", 0.8, None),
            CategoryRule("physiotherap", 0.8, "Physiotherapy"),
            CategoryRule("dermatolog", 0.9, None),
            CategoryRule("ophthalmolog", 0.9, None),
            CategoryRule("veterinar", 0.8, "Veterinary"),
        ),
    ),
    ProfileSpec(
        name="Restaurants & Food",
        slug="restaurants",
        description="Restaurants, cafes, bars, bakeries and food-and-beverage venues.",
        categories=(
            CategoryRule("restaurant", 1.0, "Restaurant"),
            CategoryRule("fast food", 0.9, None),
            CategoryRule("cafe", 0.9, None),
            CategoryRule("coffee", 0.8, None),
            CategoryRule("bakery", 0.9, None),
            CategoryRule("pizzeria", 0.9, None),
            CategoryRule("bar", 0.8, None),
            CategoryRule("food", 0.7, "Food & Beverage"),
        ),
    ),
    ProfileSpec(
        name="Marketing & Advertising",
        slug="marketing",
        description="Marketing, advertising, SEO and public-relations agencies.",
        categories=(
            CategoryRule("marketing", 1.0, "Marketing"),
            CategoryRule("advertising", 0.9, "Advertising"),
            CategoryRule("digital agency", 0.9, None),
            CategoryRule("seo", 0.7, "SEO"),
            CategoryRule("public relations", 0.8, "PR"),
        ),
    ),
    ProfileSpec(
        name="Fitness & Wellness",
        slug="fitness",
        description="Gyms, yoga and pilates studios, spas and personal trainers.",
        categories=(
            CategoryRule("gym", 1.0, "Gym"),
            CategoryRule("fitness", 0.9, "Fitness"),
            CategoryRule("personal trainer", 0.9, None),
            CategoryRule("yoga", 0.8, "Yoga"),
            CategoryRule("pilates", 0.8, None),
            CategoryRule("wellness", 0.7, None),
            CategoryRule("spa", 0.6, "Spa"),
        ),
    ),
    ProfileSpec(
        name="Education & Tutoring",
        slug="education",
        description="Schools, colleges, academies, tutoring and language centres.",
        categories=(
            CategoryRule("tutoring", 1.0, "Tutoring"),
            CategoryRule("school", 0.9, "School"),
            CategoryRule("educational institution", 0.9, None),
            CategoryRule("college", 0.9, None),
            CategoryRule("academy", 0.8, None),
            CategoryRule("language school", 0.9, None),
        ),
    ),
    ProfileSpec(
        name="Beauty & Personal Care",
        slug="beauty",
        description="Beauty salons, hair and nail salons, barbers and makeup artists.",
        categories=(
            CategoryRule("beauty salon", 1.0, "Beauty Salon"),
            CategoryRule("hair salon", 0.9, None),
            CategoryRule("nail salon", 0.9, None),
            CategoryRule("barber", 0.8, "Barber"),
            CategoryRule("makeup artist", 0.8, None),
            CategoryRule("spa", 0.6, "Spa"),
        ),
    ),
]


def iter_profile_specs() -> list[ProfileSpec]:
    """Return the global profile specifications (defensive copy of the list)."""
    return list(PROFILE_SPECS)


def validate_profile_specs(specs: list[ProfileSpec]) -> list[str]:
    """Return a list of human-readable problems with the given specs."""
    problems: list[str] = []
    seen_slugs: dict[str, int] = {}
    valid_scoring_keys = set(DEFAULT_WEIGHTS.keys())
    for spec in specs:
        if not spec.slug:
            problems.append(f"profile '{spec.name}' has empty slug")
            continue
        prev = seen_slugs.get(spec.slug)
        if prev is not None and prev == spec.version:
            problems.append(f"duplicate (slug={spec.slug}, version={spec.version})")
        seen_slugs[spec.slug] = spec.version

        if not spec.categories and not spec.keywords:
            problems.append(f"profile '{spec.slug}' has no classification rules")

        total_weight = sum(c.weight for c in spec.categories) + sum(
            k.weight for k in spec.keywords
        )
        if total_weight <= 0:
            problems.append(f"profile '{spec.slug}' has non-positive total rule weight")

        bad_keys = [k for k in spec.scoring_weights if k not in valid_scoring_keys]
        if bad_keys:
            problems.append(
                f"profile '{spec.slug}' has unknown scoring factors: {bad_keys}"
            )
        if sum(spec.scoring_weights.values()) <= 0:
            problems.append(f"profile '{spec.slug}' has non-positive scoring weight sum")
    return problems
