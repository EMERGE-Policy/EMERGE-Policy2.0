"""The model services: models that run as servers of their own, on this machine, and that nodes ask over a websocket.

    protocol.py          what both ends say: a service's identity and description, requests, replies, errors
    server.py            `ModelServer`: one model served on its port, with /healthz
    client.py            `ModelClient`: a node's connection to one service
    config.json          which services there are: each one's port, GPU and weights (config.py reads it)
    launch.py            `ModelServices`: a front end's side, every service started as a process and stopped
    sam3_server.py       SAM3: an image and a phrase in, the masks of what the phrase names out
    graspnet_server.py   GraspNet: the points a camera sees in, grasps of a parallel gripper out
    __main__.py          python -m model_services: all of them from a terminal, until Ctrl+C

A service is one model behind one port, loaded once, serving whoever asks. It knows nothing of bodies, snapshots,
ticks or nodes: it is sent arrays and returns arrays, in the frame of the camera they came from. Making a request
out of what a node has (a camera image of a snapshot, a body's gripper) and making poses out of the reply is the
node's work. Each server module names its service (`DESCRIPTOR`) and describes the formats of its payload and
result; a client takes the descriptor and checks it against the service before sending.

Who uses it: emerge's `grasp_preview` node asks SAM3 and GraspNet (client.py); the TUI starts every service when
it opens and stops the ones it started when it quits (launch.py), as `python -m model_services` does from a
terminal. The services run in the same environment as emerge, each in a process of its own.

Nothing here imports emerge, robot or tui. A server's model packages (torch, sam3, GraspNet's) are imported only
when it loads, in the service's own process, so a client imports its module for the descriptor alone.
"""

from model_services.client import ModelClient
from model_services.launch import ModelServices, ServicePhase, ServiceStatus
from model_services.protocol import ServiceDescriptor, ServiceError

__all__ = ["ModelClient", "ModelServices", "ServiceDescriptor", "ServiceError", "ServicePhase", "ServiceStatus"]
