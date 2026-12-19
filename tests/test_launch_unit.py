"""Discovery shim: makes `python3 -m unittest discover -s tests` run the launch/pool unit tests too."""

from launch_unit_tests import (  # noqa: F401
    TestBridgeWiring,
    TestFileGate,
    TestHyprIpc,
    TestLaunchReturnsWindowIdAndReadiness,
    TestCpuSampler,
    TestLoadAwareBudgets,
    TestLoadScale,
    TestPooledSandboxMetaHandling,
    TestReviewFindingsPoolAndBoot,
    TestTypedTextGatesTheSubmit,
    TestTypedTextVerification,
    TestWarmPoolLifecycle,
)

if __name__ == "__main__":
    import unittest

    unittest.main()
