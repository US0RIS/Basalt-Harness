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

    def test_mocked_lifecycle_inspects_before_start_and_removes_only_owned_container(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); ws=root/"workspace"; ws.mkdir()
            p=HyperVContainerProvider(root/"private",{"hyperv_image":"fixture"})
            p.executable="docker.exe"
            calls=[]; name=None; running=False
            def cli(argv,**kwargs):
                nonlocal name,running
                args=argv[3:];calls.append(args)
                if args[:2]==["image","inspect"]:
                    return 0,json.dumps([{"Os":"windows","Id":IMAGE}]),"","ok",0,False
                if args[0]=="create":
                    name=args[args.index("--name")+1]
                if args[:2]==["container","inspect"]:
                    info={"Name":"/"+name,"Image":IMAGE,"HostConfig":{"Isolation":"hyperv","NetworkMode":"none"},
                          "Config":{"User":"ContainerUser"},"State":{"Running":False,"ExitCode":0},
                          "Mounts":[{"Type":"bind","Source":str(kwargs["cwd"]),"Destination":r"C:\BasaltInput","RW":False}]}
                    return 0,json.dumps([info]),"","ok",0,False
                if args[0]=="start":
                    return 0,"fixture output","","ok",0,False
                return 0,"","","ok",0,False
            with patch.object(p,"available",return_value=(True,"")),patch("harness.sandbox.run_capped",side_effect=cli):
                result=p.run(ExecSpec("python","print(1)",root/"run",ws))
            self.assertEqual(result.status,"ok")
            self.assertEqual(result.stdout,"fixture output")
            self.assertEqual([a[0] for a in calls],["image","create","container","start","container","rm"])
            self.assertEqual(calls[-1],["rm","-f",name])
            self.assertFalse(list((root/"private"/"hyperv-containers").iterdir()))
