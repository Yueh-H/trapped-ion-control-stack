"""Demo 2 的核心論點：模擬值不得污染校正基準。

這不是防禦性程式設計，是資料完整性。一個假的校正參數不會拋例外，
它只會讓所有下游實驗都建立在錯誤的基礎上，然後在幾週後才被發現。
"""

import pytest

from tisl.calibration import CalibrationStore
from tisl.contracts import CalibrationEntry, CalibrationRejected, DataSource


def entry(**kw) -> CalibrationEntry:
    base = dict(
        key="raman.t_pi_us", value=4.2, data_source=DataSource.REAL,
        r_squared=0.995, measured_by_run="20260806-142211-cal-a1b2",
        valid_hours=8.0, recorded_at_h=0.0,
    )
    base.update(kw)
    return CalibrationEntry(**base)


@pytest.mark.parametrize("source", [DataSource.SOFTWARE_SIM, DataSource.PHOTON_SIM, DataSource.MANUAL])
def test_non_real_sources_can_never_be_persisted(source):
    store = CalibrationStore()
    with pytest.raises(CalibrationRejected, match="may not be persisted"):
        store.propose(entry(data_source=source))
    assert store.values == {}


def test_there_is_no_override_for_the_data_source_gate():
    """這道 gate 沒有 force 參數。找不到繞過它的公開路徑，就是它的規格。"""
    store = CalibrationStore()
    with pytest.raises(CalibrationRejected):
        store.propose(entry(data_source=DataSource.SOFTWARE_SIM), dry_run=False)


def test_real_data_with_good_fit_is_accepted():
    store = CalibrationStore()
    store.propose(entry())
    assert store.values["raman.t_pi_us"].value == 4.2


def test_low_fit_quality_is_rejected():
    store = CalibrationStore()
    with pytest.raises(CalibrationRejected, match="below floor"):
        store.propose(entry(r_squared=0.4))


def test_dry_run_never_persists():
    store = CalibrationStore()
    with pytest.raises(CalibrationRejected, match="dry-run"):
        store.propose(entry(), dry_run=True)
    assert store.values == {}


def test_rejected_proposals_are_still_recorded():
    """被拒絕的提案往往比被接受的更有除錯價值。"""
    store = CalibrationStore()
    with pytest.raises(CalibrationRejected):
        store.propose(entry(data_source=DataSource.SOFTWARE_SIM))
    assert len(store.history) == 1
    assert store.history[0]["accepted"] is False
    assert "may not be persisted" in store.history[0]["reason"]


def test_stale_values_are_refused_on_read():
    store = CalibrationStore()
    store.propose(entry(valid_hours=8.0, recorded_at_h=0.0))
    assert store.get("raman.t_pi_us", now_h=7.0).value == 4.2
    with pytest.raises(CalibrationRejected, match="stale"):
        store.get("raman.t_pi_us", now_h=9.0)


def test_missing_value_fails_closed():
    with pytest.raises(CalibrationRejected, match="no calibration value"):
        CalibrationStore().get("nope", now_h=0.0)


def test_round_trip_through_disk(tmp_path):
    store = CalibrationStore()
    store.propose(entry())
    path = tmp_path / "bkv.json"
    store.save(path)
    loaded = CalibrationStore.load(path)
    assert loaded.values["raman.t_pi_us"].data_source is DataSource.REAL
    assert loaded.values["raman.t_pi_us"].value == 4.2
