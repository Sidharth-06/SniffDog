"""Container patches: the change kind other agents' fixes arrive as, and the policy fence around it."""

import pytest
from pydantic import ValidationError

from backend.harness import Action, ActionKind, Comparator, Expectation, FixContract, Policy
from backend.harness.contract import ContainerPatch


def _contract(**patch) -> FixContract:
    return FixContract(
        hypothesis="pool too small", source="agent", source_ref="agent:bits",
        actions=[Action(kind=ActionKind.PATCH_CONTAINER, target="checkout", namespace="shop",
                        container_patch=ContainerPatch(container="app", **patch))],
        expectations=[Expectation(metric="error_rate", comparator=Comparator.DROP_PCT, value=20, within_seconds=300)],
    )


def test_patch_container_requires_a_change():
    with pytest.raises(ValidationError):
        Action(kind=ActionKind.PATCH_CONTAINER, target="checkout", container_patch=ContainerPatch(container="app"))


def test_patch_container_requires_its_patch():
    with pytest.raises(ValidationError):
        Action(kind=ActionKind.PATCH_CONTAINER, target="checkout")


def test_patch_container_round_trips_in_a_contract():
    c = _contract(env={"POOL": "20", "OLD": None})
    back = FixContract.model_validate_json(c.model_dump_json())
    assert back.actions[0].container_patch.env == {"POOL": "20", "OLD": None}
    assert c.fix_class == "unknown:patch_container"
    assert ActionKind.PATCH_CONTAINER in {a.kind for a in back.actions}


def test_bad_resource_quantity_is_refused():
    with pytest.raises(ValidationError):
        ContainerPatch(container="app", resources={"limits": {"memory": "lots"}})


def test_policy_refuses_secret_env_and_foreign_registry():
    p = Policy(allowed_image_registries=frozenset({"ghcr.io/acme"}))
    v = p.violations(_contract(env={"DB_PASSWORD": "x"}, image="docker.io/evil/app:1"))
    assert any("DB_PASSWORD" in m for m in v)
    assert any("docker.io/evil/app:1" in m for m in v)


def test_policy_allows_registry_prefix_and_plain_env():
    p = Policy(allowed_image_registries=frozenset({"ghcr.io/acme"}))
    assert p.violations(_contract(env={"POOL_SIZE": "20"}, image="ghcr.io/acme/app:1.4.2")) == []
    assert p.violations(_contract(image="ghcr.io/acme-evil/app:1")) != []


def test_other_kinds_reject_a_container_patch():
    with pytest.raises(ValidationError):
        Action(kind=ActionKind.RESTART_DEPLOYMENT, target="x", container_patch=ContainerPatch(container="a", image="i:1"))
