# CoApis Enterprise Deployment Guide

## Deployment Steps

### 1. Build the Docker Image

The enterprise code needs to be packaged into a Docker image.

#### Method 1: Copy Into the Container (For Testing)

```bash
# Copy the enterprise code into the container
docker cp /apps/ai/tool-dev/dev-coapis/coapis-agent/coapis/enterprise \
  coapis-ent-server-dev:/tmp/coapis_enterprise/

# Create a .pth file so Python can find it
docker exec coapis-ent-server-dev bash -c \
  "echo '/tmp' > /usr/local/lib/python3.11/site-packages/coapis-enterprise.pth"

# Restart the container
docker restart coapis-ent-server-dev
```

#### Method 2: Build a New Image (Recommended)

Create a Dockerfile:

```dockerfile
FROM coapis-server:latest

# Install the asyncpg dependency
RUN pip install asyncpg

# Copy the enterprise code
COPY coapis/enterprise /tmp/coapis_enterprise/

# Create the .pth file
RUN echo "/tmp" > /usr/local/lib/python3.11/site-packages/coapis-enterprise.pth

# Copy the database initialization script
COPY docker/init/postgres/03_missing_p0_p2_tables.sql /docker-entrypoint-initdb.d/
```

Build command:
```bash
docker build -t coapis-enterprise-server:latest .
```

### 2. Database Configuration

The enterprise edition requires a database connection pool. Initialize it when the application starts:

```python
# Add to the lifespan in _app.py
from coapis_enterprise.database import DatabasePool

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    await DatabasePool.initialize(
        host="172.16.6.241",
        port=4112,
        user="coapis",
        password="dev_password",
        database="coapis_enterprise_dev"
    )
    
    yield
    
    # Shutdown
    await DatabasePool.close()
```

### 3. Authentication Middleware

The enterprise API requires authentication. Make sure the request header contains:

```
Authorization: Bearer {token}
```

Authentication flow:
1. Log in to get a token: POST /api/auth/login
2. Use the token to access the enterprise API

### 4. Multi-Tenancy Configuration

Each user must be associated with a tenant:
- The user table has a tenant_id field
- The token in the request header carries tenant_id information

### 5. Permission Control

The enterprise API supports two permission modes:
- Regular users: can only access their own data
- Administrators: can access all data within the tenant

### 6. Test and Verify

```bash
# Run the test script
python /apps/ai/projects/test_chat_api.py
```

## Directory Structure

```
coapis/enterprise/
├── __init__.py          # Exports get_routers, register_plugin
├── plugin.py            # Plugin implementation
├── database.py          # Database connection pool
└── api/
    ├── __init__.py
    └── chat.py          # Chat API (sessions + messages)
```

## API Endpoints

### Session Management

- `GET /api/chat/sessions` - List sessions
- `POST /api/chat/sessions` - Create a session
- `GET /api/chat/sessions/{session_id}` - Get session details
- `PATCH /api/chat/sessions/{session_id}` - Update a session
- `DELETE /api/chat/sessions/{session_id}` - Delete a session

### Message Management

- `GET /api/chat/sessions/{session_id}/messages` - Get the message list
- `POST /api/chat/sessions/{session_id}/messages` - Create a message

### Search

- `GET /api/chat/search` - Full-text search across messages

## Notes

1. **Package name**: You must use `coapis_enterprise` (with an underscore), because the community edition hardcodes this import path
2. **Path**: A .pth file adds `/tmp` to the Python path
3. **Compatibility**: The API is fully compatible with the community edition's ChatSpec and Message models
4. **Isolation**: Multi-tenant isolation is implemented via tenant_id
5. **Auditing**: All operations are recorded in the audit_logs table
