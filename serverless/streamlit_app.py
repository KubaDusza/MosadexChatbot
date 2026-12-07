"""Entry point of the serverless version: runs the original app.py, unchanged, in the browser with stlite.

The libraries that can't run in the browser come from shims/ (see shims/README.md). The original targeted
Streamlit 1.31; stlite ships a newer Streamlit, which no longer has two calls grant_access() makes, so they are put
back here. The demo is open to everyone, so the secrets file index.html writes allows the empty access key."""

import os
import runpy
import sys
from types import SimpleNamespace

import streamlit as st

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "serverless", "shims"))


def _query_params():
    return {key: st.query_params.get_all(key) for key in st.query_params}


st.experimental_get_query_params = _query_params
st._get_query_params = _query_params
st.experimental_user = SimpleNamespace(email=None)

runpy.run_path("app.py", run_name="__main__")
