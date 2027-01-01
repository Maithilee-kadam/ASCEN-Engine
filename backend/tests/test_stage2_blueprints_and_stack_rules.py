"""Stage 2 regression tests: Stack-Accurate Blueprints & DB/Test Completeness."""

from __future__ import annotations

import json
import re

from app.agent.project_builder import (
    _build_blueprint_example_for_stack,
    build_project_plan_prompt,
    detect_project_stack,
    get_stack_rules,
    parse_project_blueprint,
    plan_generation_batches,
)


def _extract_blueprint_from_prompt(prompt: str) -> dict:
    m = re.search(r"=== BLUEPRINT_JSON ===\s*```json\s*(\{[\s\S]*?\})\s*```", prompt)
    assert m, "BLUEPRINT_JSON block missing from plan prompt"
    return json.loads(m.group(1))


def test_react_spring_boot_sqlite_blueprint_and_rules_aligned():
    goal = "Create a Student Management System using React + Vite, Spring Boot and SQLite with students CRUD."
    stack = detect_project_stack(goal)
    plan_prompt = build_project_plan_prompt(goal, stack)
    bp = _extract_blueprint_from_prompt(plan_prompt)
    paths = [f["path"] for f in bp["required_files"]]

    # Required files: DB env template, GlobalExceptionHandler, HealthController, controller test
    assert "backend/pom.xml" in paths
    assert "backend/.env.example" in paths
    assert "backend/src/main/resources/application.properties" in paths
    assert "backend/src/main/java/com/app/config/GlobalExceptionHandler.java" in paths
    assert "backend/src/main/java/com/app/controller/HealthController.java" in paths
    assert "backend/src/test/java/com/app/controller/ApiControllerTest.java" in paths
    assert "backend/src/main/java/com/app/config/SecurityConfig.java" not in paths

    # Exact SQLite JDBC & dialect dependencies
    java_deps = bp["dependencies"]["java"]
    assert "org.xerial:sqlite-jdbc" in java_deps
    assert "org.hibernate.orm:hibernate-community-dialects" in java_deps
    assert "org.springframework.boot:spring-boot-starter-test" in java_deps
    assert "org.springframework.boot:spring-boot-starter-security" not in java_deps

    # Health endpoint advertised
    assert any(ep["method"] == "GET" and ep["path"] == "/api/health" for ep in bp["api_endpoints"])

    # Consistency with get_stack_rules()
    rules = get_stack_rules(stack, "backend", goal=goal)
    assert "org.xerial:sqlite-jdbc" in rules
    assert "hibernate-community-dialects" in rules
    assert "${SPRING_DATASOURCE_URL:jdbc:sqlite:app.db}" in rules
    assert "GlobalExceptionHandler" in rules
    assert "HealthController" in rules
    assert "ApiControllerTest.java" in rules

    # Round-trip through parse_project_blueprint preserves java dependencies and tests batch
    parsed = parse_project_blueprint(plan_prompt)
    assert parsed is not None
    assert "org.xerial:sqlite-jdbc" in parsed["dependencies"]["java"]
    batches = plan_generation_batches(parsed, "backend")
    assert any(b["key"] == "tests" for b in batches)


def test_react_fastapi_sqlite_without_auth_omits_auth_packages_and_includes_health_and_tests():
    goal = "Create a Notes Manager using React + Vite, FastAPI and SQLite with notes CRUD."
    stack = detect_project_stack(goal)
    plan_prompt = build_project_plan_prompt(goal, stack)
    bp = _extract_blueprint_from_prompt(plan_prompt)
    paths = [f["path"] for f in bp["required_files"]]
    py_deps = bp["dependencies"]["python"]

    assert "backend/app/routers/health.py" in paths
    assert "backend/tests/test_api.py" in paths
    assert "backend/app/services/auth_service.py" not in paths
    assert "backend/app/routers/auth.py" not in paths

    assert "sqlalchemy" in py_deps
    assert "pytest" in py_deps
    assert "httpx" in py_deps
    assert not any("passlib" in d or "python-jose" in d for d in py_deps)
    assert any(ep["method"] == "GET" and ep["path"] == "/api/health" for ep in bp["api_endpoints"])

    rules = get_stack_rules(stack, "backend", goal=goal)
    assert "DATABASE_URL" in rules
    assert "Do NOT include `passlib` or `python-jose`" in rules
    assert "backend/tests/test_api.py" in rules
    assert "routers/health.py" in rules


def test_react_fastapi_sqlite_with_auth_includes_auth_packages_and_files():
    goal = (
        "Create a Task Tracker using React + Vite, FastAPI and SQLite.\n"
        "- User login and registration with password hashing.\n"
        "- Tasks CRUD."
    )
    stack = detect_project_stack(goal)
    plan_prompt = build_project_plan_prompt(goal, stack)
    bp = _extract_blueprint_from_prompt(plan_prompt)
    paths = [f["path"] for f in bp["required_files"]]
    py_deps = bp["dependencies"]["python"]

    assert "backend/app/services/auth_service.py" in paths
    assert "backend/app/routers/auth.py" in paths
    assert "backend/app/routers/health.py" in paths
    assert "backend/tests/test_api.py" in paths
    assert any("passlib" in d for d in py_deps)
    assert any("python-jose" in d for d in py_deps)

    rules = get_stack_rules(stack, "backend", goal=goal)
    assert "passlib[bcrypt]" in rules
    assert "python-jose[cryptography]" in rules
    assert "auth_service.py" in rules


def test_react_node_express_mysql_includes_mysql2_env_config_health_and_tests():
    goal = "Create an Inventory Manager using React + Vite, Node.js, Express and MySQL with products CRUD."
    stack = detect_project_stack(goal)
    plan_prompt = build_project_plan_prompt(goal, stack)
    bp = _extract_blueprint_from_prompt(plan_prompt)
    paths = [f["path"] for f in bp["required_files"]]
    node_deps = bp["dependencies"]["node"]

    assert "mysql2" in node_deps
    assert "express" in node_deps
    assert "cors" in node_deps
    assert "dotenv" in node_deps
    assert "bcryptjs" not in node_deps
    assert "jsonwebtoken" not in node_deps

    assert "backend/package.json" in paths
    assert "backend/.env.example" in paths
    assert "backend/src/config/db.js" in paths
    assert "backend/src/middleware/errorHandler.js" in paths
    assert "backend/src/middleware/auth.js" not in paths
    assert "backend/src/routes/health.js" in paths
    assert "backend/tests/api.test.js" in paths
    assert any(ep["method"] == "GET" and ep["path"] == "/api/health" for ep in bp["api_endpoints"])

    rules = get_stack_rules(stack, "backend", goal=goal)
    assert "`mysql2`" in rules
    assert "DB_HOST" in rules
    assert "routes/health.js" in rules
    assert "backend/tests/api.test.js" in rules
    assert "Do NOT include `bcryptjs` or `jsonwebtoken`" in rules


def test_other_db_drivers_selected_accurately_across_stacks():
    fa_mysql = detect_project_stack("Create an app with React, FastAPI and MySQL for orders")
    bp_fm, _ = _build_blueprint_example_for_stack(fa_mysql, include_auth=False)
    assert "pymysql" in bp_fm["dependencies"]["python"]

    fa_pg = detect_project_stack("Create an app with React, FastAPI and PostgreSQL for orders")
    bp_fp, _ = _build_blueprint_example_for_stack(fa_pg, include_auth=False)
    assert "psycopg2-binary" in bp_fp["dependencies"]["python"]

    ex_pg = detect_project_stack("Create an app with React, Express and PostgreSQL for orders")
    bp_ep, _ = _build_blueprint_example_for_stack(ex_pg, include_auth=False)
    assert "pg" in bp_ep["dependencies"]["node"]

    ex_sq = detect_project_stack("Create an app with React, Express and SQLite for orders")
    bp_es, _ = _build_blueprint_example_for_stack(ex_sq, include_auth=False)
    assert "better-sqlite3" in bp_es["dependencies"]["node"]

    sb_mysql = detect_project_stack("Create an app with React, Spring Boot and MySQL for orders")
    bp_sm, _ = _build_blueprint_example_for_stack(sb_mysql, include_auth=True)
    assert "com.mysql:mysql-connector-j" in bp_sm["dependencies"]["java"]
    assert "org.springframework.boot:spring-boot-starter-security" in bp_sm["dependencies"]["java"]
    assert "backend/src/main/java/com/app/config/SecurityConfig.java" in [f["path"] for f in bp_sm["required_files"]]
