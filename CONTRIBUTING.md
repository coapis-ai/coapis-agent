# Contributing to CoApis

Thank you for your interest in the CoApis project! We welcome contributions of all kinds, including code, documentation, bug reports, feature suggestions, and more.

## How to Contribute

### 1. Report Bugs

If you find a bug, please create an Issue with the following information:

- **Problem description**: A clear description of the problem
- **Reproduction steps**: Detailed steps to reproduce
- **Expected behavior**: What you think should happen
- **Actual behavior**: What actually happened
- **Environment information**:
  - OS version
  - Docker version
  - LLM service version (e.g. Ollama, OpenAI, etc.)
  - CoApis version

### 2. Suggest Features

If you have a good idea, please create an Issue labeled `feature` with:

- **Feature description**: What you want to achieve
- **Use case**: When you would need this feature
- **Alternatives**: Are there other ways to achieve a similar effect?

### 3. Submit Code

#### Development Environment Setup

```bash
# 1. Fork the project and clone it
git clone https://github.com/<your-username>/coapis-agent.git
cd coapis-agent

# 2. Create a development branch
git checkout -b feature/your-feature-name

# 3. Install backend dependencies
cd server
pip install -r requirements.txt
cd ..

# 4. Install frontend dependencies
cd client
npm install
cd ..

# 5. Start the development environment
cd docker
docker compose up -d
```

#### Local Debugging

```bash
# Backend debugging (automatically reads docker/.env)
python start_backend.py

# Frontend hot reload
cd client && npm run dev
```

#### Code Standards

**Python backend:**

- Follow the [PEP 8](https://peps.python.org/pep-0008/) style guide
- Use type hints
- All Python files must include the AGPL-3.0 license header
- Format code with `black`
- Lint with `ruff`

```bash
# Format
black server/coapis/

# Lint
ruff check server/coapis/
```

**TypeScript frontend:**

- Follow the [official TypeScript style guide](https://typescriptlang.org/docs/handbook/declaration-files/do-s-donts.html)
- Use ESLint + Prettier
- Use functional components + Hooks
- All API calls go through the `api` object from `@/api/index`

```bash
# Enter the frontend directory
cd client

# Install dependencies
npm install

# Lint
npm run lint

# Format
npx prettier --write src/
```

#### Commit Message Convention

Use the [Conventional Commits](https://www.conventionalcommits.org/) format:

```
<type>(<scope>): <description>

[optional body]

[optional footer]
```

**Language:** All commit messages (subject and body) must be written in English. The repository ships a `commit-msg` hook (`.githooks/commit-msg`) that rejects messages containing Chinese characters; enable it locally with:

```bash
git config core.hooksPath .githooks
```

**Types:**

| Type | Description |
|------|------|
| `feat` | New feature |
| `fix` | Bug fix |
| `docs` | Documentation update |
| `style` | Code formatting (no functional change) |
| `refactor` | Refactoring (no behavior change) |
| `perf` | Performance improvement |
| `test` | Testing related |
| `chore` | Build/tooling/dependencies |

**Examples:**

```
feat(agent): add on-demand skill loading based on query matching

- Add match_skills_by_query() method to SkillManager
- Integrate query-based matching in AgentCore._build_system_prompt()
- Reduce system prompt tokens by filtering irrelevant skills

fix(console): resolve SSE stream timeout issue

- Fix async iterator usage in stream_chat()
- Ensure proper cleanup on connection close
```

#### Branch Strategy

| Branch | Purpose |
|------|------|
| `main` | Production versions, stable releases |
| `develop` | Development versions, feature integration |
| `feature/*` | New feature development |
| `fix/*` | Bug fixes |
| `release/*` | Release preparation |

### 4. Improve Documentation

Documentation matters just as much! You can:

- Fix spelling/grammar errors
- Fill in missing explanations
- Add usage examples
- Translate documentation

## Code Review Process

1. Fork the project and create a feature branch
2. Commit your changes to the feature branch
3. Create a Pull Request against the `develop` branch
4. Wait for a maintainer to review
5. Revise the code based on feedback
6. Merge after the review passes

## PR Requirements

- [ ] Code passes lint checks
- [ ] Includes the necessary tests
- [ ] Updates the relevant documentation
- [ ] Follows the Conventional Commits convention
- [ ] Clearly describes what changed and why

## Community Code of Conduct

- Respect every contributor
- Use inclusive language
- Accept constructive feedback gracefully
- Focus on what is best for the community

## Questions

If you have any questions, please reach out via:

- GitHub Issues
- The project discussion board

---

Thanks again for your contribution! 🎉
