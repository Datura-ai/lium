#!/usr/bin/env python3
"""Quick example: serve a model with vLLM and reach it from your own computer only."""

from lium.sdk import Lium

lium = Lium()

node = next(n for n in lium.ls(gpu_type="RTX4090") if n.gpu_count == 1)
pod = lium.up(executor_id=node.id, name="vllm", termination_hours=2, wait=True)

# an environment of its own: vLLM needs another torch than the one the image pins
install = lium.exec(
    pod, command="uv venv -q /root/vllm-env && uv pip install -q --python /root/vllm-env vllm", timeout=1200
)
assert install["success"], install["stderr"]

# 127.0.0.1: vLLM's API key does not protect every path, so its port is not opened to the internet
job = lium.run_background(
    pod, "/root/vllm-env/bin/vllm serve Qwen/Qwen3-0.6B --host 127.0.0.1 --port 8000", name="vllm"
)
job.wait_for_port(8000, timeout=900)

print(f"vLLM is up. Forward its port:  lium port-forward {pod.name} 8000")
print("Then, in another terminal:     curl http://localhost:8000/v1/models")
print(f"The pod ends in 2 hours, or:   lium rm {pod.id} -y")
