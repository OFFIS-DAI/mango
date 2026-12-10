import random
from unittest.mock import MagicMock

import pytest

from mango import Area2D, GridSpace, GridSpaceSingle, Position2D, distance


def _agent(aid: str):
    a = MagicMock()
    a.aid = aid
    return a


def test_distance_zero():
    p = Position2D(3.0, 4.0)
    assert distance(p, p) == pytest.approx(0.0)


def test_distance_pythagorean():
    assert distance(Position2D(0, 0), Position2D(3, 4)) == pytest.approx(5.0)


def test_distance_negative_coords():
    assert distance(Position2D(-1, -1), Position2D(2, 3)) == pytest.approx(5.0)


def test_area2d_distance_basic():
    space = Area2D()
    a1, a2 = _agent("a1"), _agent("a2")
    space.move(a1, Position2D(0.0, 0.0))
    space.move(a2, Position2D(3.0, 4.0))
    assert space.distance(a1, a2) == pytest.approx(5.0)


def test_area2d_distance_symmetric():
    space = Area2D()
    a1, a2 = _agent("a1"), _agent("a2")
    space.move(a1, Position2D(1.0, 2.0))
    space.move(a2, Position2D(4.0, 6.0))
    assert space.distance(a1, a2) == pytest.approx(space.distance(a2, a1))


def test_agents_within_finds_nearby():
    space = Area2D()
    center = _agent("center")
    near = _agent("near")
    far = _agent("far")
    space.move(center, Position2D(0.0, 0.0))
    space.move(near, Position2D(1.0, 0.0))
    space.move(far, Position2D(10.0, 0.0))
    result = space.agents_within(center, 2.0, [center, near, far])
    assert near in result
    assert far not in result


def test_agents_within_excludes_center():
    space = Area2D()
    center = _agent("center")
    space.move(center, Position2D(0.0, 0.0))
    result = space.agents_within(center, 100.0, [center])
    assert result == []


def test_agents_within_exact_radius():
    space = Area2D()
    center = _agent("c")
    edge = _agent("e")
    space.move(center, Position2D(0.0, 0.0))
    space.move(edge, Position2D(5.0, 0.0))
    result = space.agents_within(center, 5.0, [center, edge])
    assert edge in result


def test_agents_within_skips_no_position():
    space = Area2D()
    center = _agent("c")
    ghost = _agent("ghost")
    space.move(center, Position2D(0.0, 0.0))
    result = space.agents_within(center, 100.0, [center, ghost])
    assert ghost not in result


def test_agents_within_empty_list():
    space = Area2D()
    center = _agent("c")
    space.move(center, Position2D(0.0, 0.0))
    assert space.agents_within(center, 5.0, []) == []


def test_move_toward_moves_partial_distance():
    space = Area2D()
    agent = _agent("a")
    target = _agent("t")
    space.move(agent, Position2D(0.0, 0.0))
    space.move(target, Position2D(10.0, 0.0))
    space.move_toward(agent, target, max_step=3.0)
    pos = space.location(agent)
    assert pos.x == pytest.approx(3.0)
    assert pos.y == pytest.approx(0.0)


def test_move_toward_reaches_target_when_close():
    space = Area2D()
    agent = _agent("a")
    target = _agent("t")
    space.move(agent, Position2D(0.0, 0.0))
    space.move(target, Position2D(2.0, 0.0))
    space.move_toward(agent, target, max_step=10.0)
    pos = space.location(agent)
    assert pos.x == pytest.approx(2.0)
    assert pos.y == pytest.approx(0.0)


def test_move_toward_diagonal():
    space = Area2D()
    agent = _agent("a")
    target = _agent("t")
    space.move(agent, Position2D(0.0, 0.0))
    space.move(target, Position2D(3.0, 4.0))
    space.move_toward(agent, target, max_step=5.0)
    pos = space.location(agent)
    assert pos.x == pytest.approx(3.0)
    assert pos.y == pytest.approx(4.0)


def test_move_toward_position2d_target():
    """Target may be a Position2D directly (not an agent)."""
    space = Area2D()
    agent = _agent("a")
    space.move(agent, Position2D(0.0, 0.0))
    space.move_toward(agent, Position2D(6.0, 0.0), max_step=2.0)
    assert space.location(agent).x == pytest.approx(2.0)


def test_move_toward_already_at_target():
    space = Area2D()
    agent = _agent("a")
    target = _agent("t")
    space.move(agent, Position2D(5.0, 5.0))
    space.move(target, Position2D(5.0, 5.0))
    space.move_toward(agent, target, max_step=1.0)
    pos = space.location(agent)
    assert pos.x == pytest.approx(5.0)
    assert pos.y == pytest.approx(5.0)


# --------------------------------------------------------------- spatial index


def _random_area(periodic: bool, n: int = 200, seed: int = 3):
    rng = random.Random(seed)
    space = Area2D(20.0, 10.0, periodic=periodic, spacing=1.5)
    agents = [_agent(f"a{i}") for i in range(n)]
    for a in agents:
        space.move(a, Position2D(rng.uniform(-2, 22), rng.uniform(-2, 12)))
    return space, agents


@pytest.mark.parametrize("periodic", [False, True])
def test_nearby_agents_matches_brute_force(periodic):
    space, agents = _random_area(periodic)
    for center in agents[:40]:
        for radius in (0.5, 2.0, 7.0):
            expected = space.agents_within(center, radius, agents)
            assert sorted(a.aid for a in space.nearby_agents(center, radius)) == sorted(
                a.aid for a in expected
            )


def test_nearby_with_offsets_point_the_short_way_across_borders():
    space = Area2D(10.0, 10.0, periodic=True, spacing=2.0)
    a, b = _agent("a"), _agent("b")
    space.move(a, Position2D(9.5, 0.5))
    space.move(b, Position2D(0.5, 9.5))
    ((other, dx, dy),) = space.nearby_with_offsets(a, 2.0)
    assert other is b
    assert (dx, dy) == pytest.approx((1.0, -1.0))
    assert space.distance(a, b) == pytest.approx(2**0.5)


def test_periodic_move_wraps_positions():
    space = Area2D(10.0, 5.0, periodic=True)
    a = _agent("a")
    space.move(a, Position2D(12.0, -1.0))
    assert (space.location(a).x, space.location(a).y) == pytest.approx((2.0, 4.0))
    space.move_toward(a, Position2D(9.0, 4.0), max_step=1.0)  # 3 units the short way
    assert (space.location(a).x, space.location(a).y) == pytest.approx((1.0, 4.0))


def test_area_install_and_uninstall():
    space = Area2D()
    a, b = _agent("a"), _agent("b")
    space.install(a, position=Position2D(1.0, 1.0))
    space.install(b)  # no position yet: placed by initialize()
    assert space.has_position(a) and not space.has_position(b)
    space.move(b, Position2D(1.5, 1.0))
    space.uninstall(a)
    assert not space.has_position(a)
    assert space.nearby_agents(b, 5.0) == []


# --------------------------------------------------------------------- grids


def test_grid_single_places_agents_in_distinct_empty_cells():
    space = GridSpaceSingle(2, 2, rng=random.Random(1))
    agents = [_agent(f"a{i}") for i in range(4)]
    for a in agents:
        space.install(a)
    assert sorted(space.location(a) for a in agents) == [(0, 0), (0, 1), (1, 0), (1, 1)]
    with pytest.raises(ValueError):
        space.install(_agent("extra"))


def test_grid_single_move_and_occupancy():
    space = GridSpaceSingle(3, 3)
    a, b = _agent("a"), _agent("b")
    space.install(a, position=(0, 0))
    space.install(b, position=(1, 1))
    with pytest.raises(ValueError):
        space.move(a, (1, 1))
    with pytest.raises(ValueError):
        space.install(_agent("c"), position=(0, 0))
    space.move(a, (2, 2))
    assert space.agent_at((2, 2)) is a and space.agent_at((0, 0)) is None
    space.uninstall(b)
    assert space.agent_at((1, 1)) is None and not space.has_position(b)


def test_grid_single_nearby_agents_uses_square_neighbourhood():
    space = GridSpaceSingle(5, 5)
    center, corner, far = _agent("c"), _agent("k"), _agent("f")
    space.install(center, position=(2, 2))
    space.install(corner, position=(3, 3))
    space.install(far, position=(4, 4))
    assert space.nearby_agents(center) == [corner]
    assert sorted(a.aid for a in space.nearby_agents(center, radius=2)) == ["f", "k"]


def test_grid_single_move_to_random_empty():
    space = GridSpaceSingle(2, 1, rng=random.Random(5))
    a = _agent("a")
    space.install(a, position=(0, 0))
    space.move_to_random_empty(a)
    assert space.location(a) == (1, 0) and space.agent_at((0, 0)) is None
    space.install(_agent("b"), position=(0, 0))
    space.move_to_random_empty(a)  # grid full: stays
    assert space.location(a) == (1, 0)


def test_grid_shares_cells_and_finds_neighbours():
    space = GridSpace(4, 4)
    a, b, c, far = _agent("a"), _agent("b"), _agent("c"), _agent("far")
    space.install(a, position=(1, 1))
    space.install(b, position=(1, 1))
    space.install(c, position=(2, 2))
    space.install(far, position=(3, 3))
    assert space.agents_at((1, 1)) == [a, b]
    assert space.nearby_agents(a) == [b, c]
    space.uninstall(b)
    assert space.agents_at((1, 1)) == [a]


def test_grid_random_walk_moves_one_cell_and_stays_inside():
    space = GridSpace(3, 3, rng=random.Random(7))
    a = _agent("a")
    space.install(a, position=(0, 0))
    for _ in range(200):
        x0, y0 = space.location(a)
        space.random_walk(a)
        x, y = space.location(a)
        assert max(abs(x - x0), abs(y - y0)) == 1
        assert 0 <= x < 3 and 0 <= y < 3


def test_grid_rejects_positions_outside():
    space = GridSpace(2, 2)
    with pytest.raises(ValueError):
        space.install(_agent("a"), position=(2, 0))
