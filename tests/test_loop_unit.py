"""Discovery shim: makes `python3 -m unittest discover -s tests` run the action-loop unit tests too."""

from loop_unit_tests import (  # noqa: F401
    TestLoopDispatchAndPerception,
    TestLoopInvariants,
    TestOcrChangedRegion,
    TestReviewFindings,
    setUpModule,
    tearDownModule,
)

if __name__ == "__main__":
    import unittest

    unittest.main()
