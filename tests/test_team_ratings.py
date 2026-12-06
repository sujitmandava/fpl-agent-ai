

def test_prior_falls_back_to_overall_strength_when_attack_defence_are_zero():
    import pandas as pd
    from fpl_agent.forecast.team_ratings import _strength_prior
    teams = pd.DataFrame({"id": [1, 2, 3], "strength_overall_home": [5, 3, 2],
                          "strength_overall_away": [5, 3, 2],
                          "strength_attack_home": 0, "strength_attack_away": 0,
                          "strength_defence_home": 0, "strength_defence_away": 0})
    att, dfn = _strength_prior(teams)
    assert att[1] > att[2] > att[3]
    assert dfn[1] < dfn[2] < dfn[3]          # stronger side concedes less


def test_no_strengths_at_all_means_no_prior():
    import pandas as pd
    from fpl_agent.forecast.team_ratings import _strength_prior
    teams = pd.DataFrame({"id": [1, 2], "strength_overall_home": [0, 0], "strength_overall_away": [0, 0]})
    assert _strength_prior(teams) == ({}, {})
