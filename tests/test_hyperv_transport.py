import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from harness.sandbox import ExecSpec, SandboxManager, HyperVContainerProvider
from harness.hyperv_container import create_args,validate_container,local_cli

IMAGE="sha256:"+"a"*64

class HyperVTransportTests(unittest.TestCase):
    def test_request_explicit_isolation_no_network_or_pull(self):
        spec=ExecSpec("python","print(1)",Path("."),Path("."))
        args=create_args("basalt-hyperv-test",IMAGE,r"C:\staging",spec,None)
        for flag in ("--isolation=hyperv","--network=none","--pull=never","--user","ContainerUser"):
            self.assertIn(flag,args)
        self.assertNotIn("print(1)",args)
        self.assertEqual(local_cli("docker.exe"),["docker.exe","--host","npipe:////./pipe/docker_engine"])
    def test_effective_config_validation_rejects_weakening(self):
        info={"Name":"/basalt-hyperv-test","Image":IMAGE,"HostConfig":{"Isolation":"hyperv","NetworkMode":"none"},
              "Config":{"User":"ContainerUser"},"State":{"Running":False},
              "Mounts":[{"Type":"bind","Source":r"C:\staging","Destination":r"C:\BasaltInput","RW":False}]}
        validate_container(info,"basalt-hyperv-test",IMAGE,r"C:\staging")
        info["HostConfig"]["Isolation"]="process"
        with self.assertRaises(ValueError):validate_container(info,"basalt-hyperv-test",IMAGE,r"C:\staging")
        info["HostConfig"]["Isolation"]="hyperv"
        info["Mounts"][0]["RW"]=True
        with self.assertRaises(ValueError):validate_container(info,"basalt-hyperv-test",IMAGE,r"C:\staging")
    def test_no_automatic_selection_or_strong_claim(self):
        p=HyperVContainerProvider(Path("."),{})
        self.assertNotIn("hyperv",SandboxManager.ORDER)
        self.assertFalse(p.available()[0])
        self.assertFalse(p.iso.verified)
        with patch.object(p,"available",return_value=(True,"")),patch("harness.sandbox.run_capped") as run:
            r=p.run(ExecSpec("command","echo test",Path("."),Path("."),allow_network=True))
            self.assertEqual(r.status,"sandbox_error")
            run.assert_not_called()
