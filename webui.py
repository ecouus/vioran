"""Web console (controller or single machine).

systemd and manage.sh start the service by this file's path; the code is in
vioran/webui.py.
"""
from vioran.webui import main

if __name__ == '__main__':
    main()
