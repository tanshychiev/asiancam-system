# TEST ONLY: build an isolated test database from current models, not production migrations.
from asiancam_system.settings import *
MIGRATION_MODULES = {app: None for app in ['vendors','customers','stock','accounting','core','clients','workspaces','reports','dashboard']}
ALLOWED_HOSTS = ['localhost','testserver']
