"""Prevent a reused task label from granting an old task's privileges.

The catalog keeps the issue ID observed for each source, including JSON
roster entries. Some live readers still accept just the task label. Until
these readers can distinguish generations, two IDs for that label must not
coexist in the catalog and its mutable inputs. Old plans, publications,
closed polls, answers, and delivery receipts remain historical evidence.
"""


def current_issue_sql(service, task):
    """Resolve trusted SQL expressions just like identity_catalog._issue_for."""
    return f"""COALESCE(
        (SELECT i.issue_id FROM issues i WHERE i.service_id={service}
         AND i.name={task} AND i.state!='historical'),
        (SELECT x.issue_id FROM identity_sources x WHERE x.service_id={service}
         AND x.source_table='historical_task' AND x.retired_at IS NULL
         AND json_extract(x.source_key,'$[0]')={task})
    )"""


def stale_contact(db, service, task, account):
    from .member_key_migration import installed

    if not installed(db):
        return False
    # A new contact in the same replacement transaction gets an ID at commit.
    current = current_issue_sql(":service", ":task")
    return db.execute(
        "SELECT 1 FROM responsible_contacts WHERE service_id=:service AND task=:task "
        f"AND telegram_id=:account AND issue_id IS NOT NULL AND issue_id IS NOT {current} LIMIT 1",
        {"service": service, "task": task, "account": account},
    ).fetchone() is not None


def reject_active_reuse(db):
    from .service_registry import _username_binding_cutoff

    # Only current source revisions participate. A reference deliberately
    # removed before the new task was added must not prevent the operation.
    conflict = db.execute(
        """
        SELECT 1
        FROM service_tasks t
        JOIN issues old ON old.service_id=t.service_id AND old.name=t.name AND old.issue_id!=t.issue_id
        JOIN identity_sources x ON x.service_id=old.service_id AND x.issue_id=old.issue_id
        WHERE x.retired_at IS NULL AND (
            x.source_table IN ('responsible_contacts','service_members','service_task_dependencies',
                               'group_reminders','user_reminder_texts','service_confirmations','service_replacements')
            OR (x.source_table='replacement_polls' AND EXISTS (
                SELECT 1 FROM replacement_polls p WHERE p.service_id=t.service_id
                AND p.poll_id=json_extract(x.source_key,'$[0]') AND p.task=t.name AND p.status='open'
            ))
            OR (x.source_table='readiness_runs' AND EXISTS (
                SELECT 1 FROM readiness_runs p WHERE p.service_id=t.service_id
                AND p.id=json_extract(x.source_key,'$[0]') AND p.status='open'
            ))
            OR (x.source_table='username_bindings' AND EXISTS (
                SELECT 1 FROM username_bindings b WHERE b.service_id=t.service_id AND b.created_at>=?
                AND ((b.task=t.name AND b.issue_id=old.issue_id) OR (b.name=json_extract(x.source_key,'$[0]')
                     AND b.task=json_extract(x.source_key,'$[1]')))
            ))
        ) LIMIT 1
        """,
        (_username_binding_cutoff(),),
    ).fetchone()
    if conflict:
        raise ValueError(
            "Название прежней задачи ещё используется. Проверьте состав, привязки и напоминания "
            "или выберите другое название."
        )
