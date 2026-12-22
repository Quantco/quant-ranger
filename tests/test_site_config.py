from dataclasses import replace

import pytest
from pydantic import ValidationError

from quant_ranger.site_config import SiteConfig


def test_copier_migration_lowercases_templates() -> None:
    migration = replace(
        SiteConfig().copier_migrations["example"],
        templates=frozenset({"GitHub.Example/QuantCo/Copier-Template"}),
    )

    assert migration.templates == frozenset({"github.example/quantco/copier-template"})


def test_copier_migration_rejects_malformed_templates() -> None:
    with pytest.raises(ValueError, match="expected 'host/owner/name'"):
        replace(
            SiteConfig().copier_migrations["example"],
            templates=frozenset({"quantco/copier-template"}),
        )


def test_site_config_lowercases_trusted_templates() -> None:
    site_config = SiteConfig(
        copier_trusted_templates={"GitHub.Example/quantco/Copier-Template"}
    )

    assert site_config.copier_trusted_templates == frozenset(
        {"github.example/quantco/copier-template"}
    )


@pytest.mark.parametrize(
    "template",
    [
        "quantco/copier-template",
        "github.example/quantco/copier-template/extra",
        "https://github.example/quantco/copier-template",
        "github.example/quantco/copier template",
    ],
)
def test_site_config_rejects_malformed_trusted_templates(template: str) -> None:
    with pytest.raises(ValidationError, match="expected 'host/owner/name'"):
        SiteConfig(copier_trusted_templates={template})


def test_copier_migration_lowercases_owners() -> None:
    migration = replace(
        SiteConfig().copier_migrations["example"],
        owners=frozenset({"QuantCo", "quantco2"}),
    )

    assert migration.owners == frozenset({"quantco", "quantco2"})


@pytest.mark.parametrize("owners", [frozenset(), frozenset({"quantco/repo"})])
def test_copier_migration_rejects_invalid_owners(owners: frozenset[str]) -> None:
    with pytest.raises(ValueError, match="Invalid Copier migration owners"):
        replace(SiteConfig().copier_migrations["example"], owners=owners)


def test_site_config_lowercases_updater_owners() -> None:
    site_config = SiteConfig(
        updater_owners={"zizmor": frozenset({"QuantCo"})},
    )

    assert site_config.updater_owners == {"zizmor": frozenset({"quantco"})}


@pytest.mark.parametrize("owners", [frozenset(), frozenset({" quantco"})])
def test_site_config_rejects_invalid_updater_owners(owners: frozenset[str]) -> None:
    with pytest.raises(ValidationError, match="owners for updater 'zizmor'"):
        SiteConfig(updater_owners={"zizmor": owners})


def test_site_config_lowercases_updater_ignored_repositories() -> None:
    site_config = SiteConfig(
        updater_ignored_repositories={"zizmor": {"QuantCo/Legacy": "Generated."}},
    )

    assert site_config.updater_ignored_repositories == {
        "zizmor": {"quantco/legacy": "Generated."}
    }


@pytest.mark.parametrize(
    ("repositories", "message"),
    [
        ({"legacy": "Generated."}, "expected 'owner/name'"),
        ({"quantco/legacy/extra": "Generated."}, "expected 'owner/name'"),
        ({"quantco/ legacy": "Generated."}, "expected 'owner/name'"),
        ({"quantco/legacy": " "}, "expected a reason"),
        (
            {"quantco/legacy": "Generated.", "QuantCo/Legacy": "Generated."},
            "listed more than once",
        ),
    ],
)
def test_site_config_rejects_invalid_updater_ignored_repositories(
    repositories: dict[str, str], message: str
) -> None:
    with pytest.raises(
        ValidationError, match=f"ignored repository for updater 'zizmor'.*{message}"
    ):
        SiteConfig(updater_ignored_repositories={"zizmor": repositories})


def test_site_config_rejects_migration_without_common_copier_migration_owner() -> None:
    with pytest.raises(ValidationError, match="shares no owner with"):
        SiteConfig(
            updater_owners={"copier-migration": frozenset({"quantco"})},
            copier_migrations={
                "example": replace(
                    SiteConfig().copier_migrations["example"],
                    owners=frozenset({"quantco2"}),
                )
            },
        )


def test_site_config_accepts_migration_with_common_copier_migration_owner() -> None:
    site_config = SiteConfig(
        updater_owners={"copier-migration": frozenset({"quantco", "quantco2"})},
        copier_migrations={
            "example": replace(
                SiteConfig().copier_migrations["example"],
                owners=frozenset({"quantco2"}),
            )
        },
    )

    assert site_config.copier_migrations["example"].owners == frozenset({"quantco2"})


def test_site_config_shares_no_templates_by_default() -> None:
    assert SiteConfig().copier_shared_templates is None


def test_site_config_lowercases_shared_templates() -> None:
    site_config = SiteConfig(
        copier_shared_templates=frozenset({"GitHub.com/QuantCo/Copier-Template"})
    )

    assert site_config.copier_shared_templates == frozenset(
        {"github.com/quantco/copier-template"}
    )


def test_site_config_rejects_shared_templates_without_repository() -> None:
    with pytest.raises(ValidationError, match="Invalid shared template"):
        SiteConfig(copier_shared_templates=frozenset({"github.com/quantco"}))
