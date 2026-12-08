"""Monitor service: samples the GPUs, runs the task queue and sends notifications.

systemd and manage.sh start the service by this file's path; the code is in
vioran/monitor.py.
"""
from vioran.monitor import main

if __name__ == '__main__':
    main()
