"""
How the tests that run the interface through Streamlit's AppTest import it.

They skip where streamlit is not installed, and only there (issue #669). A
streamlit that is installed and does not import - the way a Python version
that breaks it or one of its dependencies shows - fails them instead: hidden
as a skip, such a break would go unnoticed. Each of them does

    AppTest = None
    if streamlit_installed():
        with importing_streamlit():
            from streamlit.testing.v1 import AppTest

and skips with @unittest.skipIf(AppTest is None, ...).
tests/test_streamlit_support.py holds every test module that imports from
streamlit to this.
"""

import contextlib
import importlib.util
import traceback


def streamlit_installed():
    """Whether streamlit is installed - not whether it imports, which is for the import to find out."""
    return importlib.util.find_spec('streamlit') is not None


@contextlib.contextmanager
def importing_streamlit():
    """
    Turns an ImportError from the imports inside into a failure that says so.

    What went wrong goes into the message, frames and all, and the context
    is suppressed: Python 3.15's traceback, writing out a chain that leads
    to such an error, imports the broken package once more and fails with
    it, taking the whole test run down with no result at all. format_tb()
    only walks the frames.
    """
    try:
        yield
    except ImportError as broken:
        raise ImportError('streamlit is installed and does not import: %r\n%s'
                          % (broken, ''.join(traceback.format_tb(broken.__traceback__)))) from None
