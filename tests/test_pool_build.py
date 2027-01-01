from datetime import datetime, timezone
import pytest

from ladder_server.pool_build import add_prints, md_rules, ocg_rules


def test_effective_limits_and_passcodes_from_md_mapping():
    rows={"i":{"gameId":"20","release":"2026-01-01T00:00:00Z","banStatus":"Forbidden"},
          "j":{"gameId":"21","release":"2026-01-01T00:00:00Z","banStatus":None}}
    delta=[{"date":"2027-01-08T07:30:00Z","changes":[{"card":{"_id":"i"},"to":"Forbidden"},
           {"card":{"_id":"j"},"from":"Limited 2"}]},
           {"date":"2026-12-04T06:00:00Z","changes":[]}]
    def at(day):
        return md_rules(rows,delta,{20:101,21:102},datetime(2027,1,day,12,tzinfo=timezone.utc))
    assert at(1)==("2026-12-04",{101,102},{102:2})
    rows["i"]["banStatus"]=None
    rows["j"]["banStatus"]="Limited 2"
    assert at(9)==("2027-01-08",{101,102},{101:0})


def test_artwork_extension_only_preserves_verified_originals():
    data=dict(md=[[10,100]],md_artworks=[])
    assert add_prints(data,[[20,10]])=={10:100,20:100}
    assert add_prints(data,[[20,10]])=={10:100,20:100}
    with pytest.raises(ValueError):
        add_prints(data,[[21,20]])


def test_truncated_ocg_download(tmp_path):
    with pytest.raises(ValueError):
        ocg_rules(tmp_path,b"!2027.1\n#forbidden\n123 0\n",None,datetime.now(timezone.utc))
