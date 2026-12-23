import stat

from ergon.childenv import child_env
from ergon.state import Holder, StateDir


def test_secrets_are_mode_600_and_dirs_700(tmp_path):
    st = StateDir("lab", root=tmp_path)
    st.ensure()
    p = st.write_secret("master.key", "s3cret")
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE(st.secrets.stat().st_mode) == 0o700
    assert st.read_secret("master.key") == "s3cret"
    assert st.read_secret("missing") is None


def test_sidecars_round_trip_and_bad_ones_are_skipped(tmp_path):
    st = StateDir("lab", root=tmp_path)
    st.ensure()
    st.record(Holder("cabal", 101, 101, 7400, ["cbl", "daemon", "up"], 1.0))
    (st.run / "junk.json").write_text("{not json")
    assert [h.child for h in st.holders()] == ["cabal"]
    st.forget("cabal")
    assert st.holders() == []


def test_child_env_passes_only_base_and_its_prefix():
    parent = {"PATH": "/bin", "HOME": "/h", "CABAL_HOME": "/c", "TECHNE_HOME": "/t",
              "ANTHROPIC_API_KEY": "sk", "AWS_SECRET_ACCESS_KEY": "x", "HTTPS_PROXY": "p"}
    env = child_env(["CABAL_"], parent=parent)
    assert env == {"PATH": "/bin", "HOME": "/h", "CABAL_HOME": "/c", "HTTPS_PROXY": "p"}


def test_a_model_key_never_passes_by_prefix_but_can_be_set_deliberately():
    parent = {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk"}
    assert "ANTHROPIC_API_KEY" not in child_env(["ANTHROPIC_"], parent=parent)
    env = child_env(["DAEDALUS_"], extra={"ANTHROPIC_API_KEY": "from-key-file"}, parent=parent)
    assert env["ANTHROPIC_API_KEY"] == "from-key-file"
