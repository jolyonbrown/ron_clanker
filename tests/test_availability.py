"""Gameweek-aware availability: FPL's chance of playing describes the
next round only; later GWs read return dates from the news."""

from datetime import datetime, timezone

import pytest

from ml.prediction.availability import (
    availability_factor, misses_gameweeks, parse_return_date,
    RETURN_FROM_INJURY_FACTOR,
)

NOW = datetime(2026, 9, 23, 7, tzinfo=timezone.utc)
GW6 = datetime(2026, 10, 10, 10, tzinfo=timezone.utc)
GW7 = datetime(2026, 10, 17, 10, tzinfo=timezone.utc)
GW8 = datetime(2026, 10, 23, 17, 30, tzinfo=timezone.utc)
GW9 = datetime(2026, 10, 31, 11, tzinfo=timezone.utc)
UPCOMING = [GW6, GW7, GW8, GW9]


def avail(status, chance, news, gw):
    return availability_factor(status, chance, news, gw, GW6, NOW)


class TestParseReturnDate:
    @pytest.mark.parametrize('news,expected', [
        ('Suspended until 17 Oct', (2026, 10, 17)),
        ('Hamstring injury - Expected back 10 Oct', (2026, 10, 10)),
        ('Foot injury - Expected back 7 Nov', (2026, 11, 7)),
    ])
    def test_dated_news(self, news, expected):
        d = parse_return_date(news, NOW)
        assert (d.year, d.month, d.day) == expected

    @pytest.mark.parametrize('news', [
        'Knee injury - Unknown return date', 'Groin injury - 75% chance of playing',
        '', None, 'Has joined Al Hilal permanently'])
    def test_undated_news(self, news):
        assert parse_return_date(news, NOW) is None

    def test_year_rolls_over_in_winter(self):
        d = parse_return_date('Expected back 5 Jan',
                              datetime(2026, 12, 20, tzinfo=timezone.utc))
        assert d.year == 2027


class TestAvailabilityFactor:
    def test_available_player(self):
        assert [avail('a', None, '', g) for g in UPCOMING] == [1.0] * 4

    def test_left_the_league_is_out_everywhere(self):
        assert [avail('u', 0, 'Has joined Al Hilal permanently', g)
                for g in UPCOMING] == [0.0] * 4

    def test_suspension_ends_on_its_date(self):
        # the GW5 2026-27 Foden case: out GW6, back GW7
        got = [avail('s', 0, 'Suspended until 17 Oct', g) for g in UPCOMING]
        assert got == [0.0, 1.0, 1.0, 1.0]

    def test_dated_injury_return_discount_then_clear(self):
        news = 'Hamstring injury - Expected back 16 Oct'
        got = [avail('i', 0, news, g) for g in UPCOMING]
        assert got == [0.0, RETURN_FROM_INJURY_FACTOR, 1.0, 1.0]

    def test_long_injury_stays_out(self):
        got = [avail('i', 0, 'Foot injury - Expected back 7 Nov', g)
               for g in UPCOMING]
        assert got == [0.0] * 4

    def test_unknown_return_carries_the_chance(self):
        got = [avail('i', 0, 'Knee injury - Unknown return date', g)
               for g in UPCOMING]
        assert got == [0.0] * 4

    def test_doubt_is_about_the_next_match_only(self):
        got = [avail('d', 75, 'Groin injury - 75% chance of playing', g)
               for g in UPCOMING]
        assert got == [0.75, 1.0, 1.0, 1.0]

    def test_missing_deadlines_fall_back_to_chance(self):
        assert availability_factor('d', 50, '', None, None, NOW) == 0.5


class TestMissesGameweeks:
    def test_short_suspension_is_not_a_long_absence(self):
        assert misses_gameweeks('s', 0, 'Suspended until 17 Oct',
                                UPCOMING, NOW) == 1

    def test_long_injury(self):
        assert misses_gameweeks('i', 0, 'Foot injury - Expected back 7 Nov',
                                UPCOMING, NOW) == 4

    def test_unknown_return_counts_as_long(self):
        assert misses_gameweeks('i', 0, 'Knee injury - Unknown return date',
                                UPCOMING, NOW) == 4
