"""Several peers must travel as one -PairedAddress occurrence."""

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "bin" / "hashi_remote_ctl.ps1"


def test_several_peers_travel_as_one_comma_separated_parameter():
    text = SCRIPT.read_text(encoding="utf-8-sig")
    assert '$PairedArguments += @("-PairedAddress"' not in text
    assert "$JoinedAddresses" in text
    assert '-join ","' in text