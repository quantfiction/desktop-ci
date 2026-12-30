import os

os.environ.setdefault('DESKTOP_CI_HOST', 'ci@desktop-host.example')
os.environ.setdefault('DESKTOP_CI_RUNNER_ID', '00000000-0000-4000-8000-000000000001')
os.environ.setdefault('DESKTOP_CI_GUEST', 'ci-admin@192.0.2.10')
os.environ.setdefault('DESKTOP_CI_UNREACHABLE', '[["192.0.2.1", 22], ["198.51.100.1", 22], ["203.0.113.1", 22]]')
