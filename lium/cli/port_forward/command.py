"""Port forward command implementation."""

import shutil
import socket
import subprocess
import threading
from typing import List, Optional
import click

from lium.sdk import Lium, PodInfo
from lium.cli import ui
from lium.cli.ssh.actions import with_ssh_options
from lium.cli.utils import (
    CliFailure,
    EXIT_GENERAL_ERROR,
    EXIT_POD_NOT_FOUND,
    EXIT_SSH_ERROR,
    handle_errors,
    parse_targets,
)


def get_port_mapping(pod: PodInfo, internal_port: int) -> Optional[int]:
    """Get the external port for an internal port."""
    if not pod.ports:
        return None
    return pod.ports.get(str(internal_port))


def forward_connection(client_sock: socket.socket, remote_host: str, remote_port: int):
    """Forward data between client and remote."""
    try:
        remote_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        remote_sock.connect((remote_host, remote_port))

        def forward(src, dst):
            try:
                while True:
                    data = src.recv(4096)
                    if not data:
                        break
                    dst.sendall(data)
            except:
                pass
            finally:
                try:
                    src.close()
                    dst.close()
                except:
                    pass

        t1 = threading.Thread(target=forward, args=(client_sock, remote_sock), daemon=True)
        t2 = threading.Thread(target=forward, args=(remote_sock, client_sock), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    except Exception as e:
        ui.dim(f"Connection error: {e}")
        client_sock.close()


def forward_over_ssh(ssh_argv: List[str], huid: str, port: int, local_port: int) -> None:
    """Tunnel to a port only the pod itself can reach, until Ctrl+C."""
    ui.success(f"Forwarding localhost:{local_port} -> {huid} port {port}, over SSH")
    ui.dim("Press Ctrl+C to stop")
    try:
        result = subprocess.run(with_ssh_options(ssh_argv, [
            "-N", "-L", f"127.0.0.1:{local_port}:localhost:{port}",
            "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15",
            # not over a ControlMaster of the user's: the master would keep the forward after Ctrl+C
            "-S", "none",
        ]), check=False)
    except KeyboardInterrupt:
        ui.dim("\nPort forwarding stopped")
        return
    raise CliFailure(
        "ssh_failed", f"The SSH tunnel to pod '{huid}' ended (ssh exit code {result.returncode})", EXIT_SSH_ERROR
    )


@click.command("port-forward")
@click.argument("target")
@click.argument("port", type=int)
@click.option("--local-port", "-l", type=int, help="Local port to bind (defaults to same as internal port)")
@handle_errors
def port_forward_command(target: str, port: int, local_port: Optional[int]):
    """Forward a local port to a pod's internal port.

    \b
    TARGET: Pod identifier - can be:
      - Pod name/ID (eager-wolf-aa)
      - Index from 'lium ps' (1, 2, 3)

    PORT: The port on the pod to forward to.

    A port the pod publishes (Ports in 'lium ps') is reached at its public
    address over plain TCP. Any other port goes through an SSH tunnel, which
    also reaches a server that listens on 127.0.0.1 in the pod.

    \b
    Examples:
      lium port-forward 1 8000              # Forward localhost:8000 -> pod's port 8000
      lium port-forward eager-wolf-aa 8080  # Forward localhost:8080 -> pod's port 8080
      lium port-forward 1 8000 -l 3000      # Forward localhost:3000 -> pod's port 8000
    """
    if local_port is None:
        local_port = port

    lium = Lium()
    all_pods = ui.load("Loading pods", lambda: lium.ps())

    if not all_pods:
        raise CliFailure("pod_not_found", "No active pods", EXIT_POD_NOT_FOUND)

    pods = parse_targets(target, all_pods)
    pod = pods[0] if pods else None

    if not pod:
        raise CliFailure("pod_not_found", f"Pod '{target}' not found", EXIT_POD_NOT_FOUND)

    if pod.status.lower() != "running":
        raise CliFailure(
            "pod_not_running",
            f"Pod '{pod.huid}' is not running (status: {pod.status})",
            EXIT_GENERAL_ERROR,
        )

    external_port = get_port_mapping(pod, port)
    if not external_port:
        try:
            if not shutil.which("ssh"):
                raise ValueError("no 'ssh' command on this computer")
            ssh_argv = lium.ssh_argv(pod)
        except ValueError as e:
            no_tunnel = str(e)
        else:
            return forward_over_ssh(ssh_argv, pod.huid, port, local_port)
        available_ports = list(pod.ports.keys()) if pod.ports else []
        # The hint travels inside the message: printed on its own it would land
        # above the error it explains, because the error is rendered on the way out.
        message = f"Port {port} is not exposed on pod '{pod.huid}', and an SSH tunnel is not possible: {no_tunnel}"
        if available_ports:
            message += f"\nAvailable internal ports: {', '.join(available_ports)}"
        raise CliFailure("port_not_exposed", message, EXIT_GENERAL_ERROR)

    host = pod.executor.ip if pod.executor else pod.host
    if not host:
        raise CliFailure(
            "host_unknown",
            f"Cannot determine host IP for pod '{pod.huid}'",
            EXIT_GENERAL_ERROR,
        )

    ui.success(f"Forwarding localhost:{local_port} -> {host}:{external_port} (pod port {port})")
    ui.dim("Press Ctrl+C to stop")

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    try:
        server.bind(("127.0.0.1", local_port))
        server.listen(5)

        while True:
            client_sock, addr = server.accept()
            thread = threading.Thread(
                target=forward_connection,
                args=(client_sock, host, external_port),
                daemon=True
            )
            thread.start()

    except KeyboardInterrupt:
        ui.dim("\nPort forwarding stopped")
    except OSError as e:
        raise CliFailure(
            "port_bind_failed",
            f"Failed to bind to port {local_port}: {e}",
            EXIT_GENERAL_ERROR,
        )
    finally:
        server.close()
