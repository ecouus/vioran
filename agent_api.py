"""Node Agent API, polled by the controller.

systemd and manage.sh start the service by this file's path; the code is in
vioran/agent_api.py.
"""
from vioran.agent_api import main

if __name__ == '__main__':
    main()
