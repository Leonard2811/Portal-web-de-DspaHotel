import os
import sys
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone


_backup_lock = threading.Lock()
_scheduler_started = False


def get_backup_dir():
    """Retorna el directorio de respaldos y asegura su existencia."""
    backup_dir = Path(settings.BASE_DIR) / 'backups'
    backup_dir.mkdir(exist_ok=True)
    return backup_dir


def is_valid_backup_filename(filename):
    """Valida que el nombre del archivo de respaldo sea seguro y permitido."""
    if not filename or '/' in filename or '\\' in filename or '..' in filename:
        return False
    return (
        (filename.startswith('db_backup_') or filename.startswith('db_pre_restore_'))
        and filename.endswith('.sqlite3')
    )


def validate_sqlite_file(file_path):
    """Verifica que un archivo corresponda a una base de datos SQLite 3 íntegra."""
    path = Path(file_path)
    if not path.exists() or path.stat().st_size < 100:
        return False
    try:
        with open(path, 'rb') as f:
            header = f.read(16)
        if header != b'SQLite format 3\x00':
            return False

        conn = sqlite3.connect(str(path))
        try:
            cur = conn.cursor()
            cur.execute('PRAGMA quick_check')
            row = cur.fetchone()
            if not row or row[0] != 'ok':
                return False
            cur.execute("SELECT name FROM sqlite_master LIMIT 1")
            cur.fetchall()
        finally:
            conn.close()
        return True
    except Exception:
        return False


def create_sqlite_backup(prefix='db_backup_'):
    """Crea una copia de seguridad consistente de la base de datos SQLite."""
    backup_dir = get_backup_dir()
    db_path = Path(str(settings.DATABASES['default']['NAME']))
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    backup_name = f'{prefix}{timestamp}.sqlite3'
    backup_path = backup_dir / backup_name

    # Evitar colisión si se crean dos respaldos en el mismo segundo
    counter = 1
    while backup_path.exists():
        backup_name = f'{prefix}{timestamp}_{counter}.sqlite3'
        backup_path = backup_dir / backup_name
        counter += 1

    if db_path.exists():
        src_conn = sqlite3.connect(str(db_path))
        dst_conn = sqlite3.connect(str(backup_path))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
    else:
        # Fallback para bases de datos SQLite en memoria durante pruebas
        conn = sqlite3.connect(str(backup_path))
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS _backup_meta (created_at TIMESTAMP)")
            conn.commit()
        finally:
            conn.close()

    return backup_name, backup_path


def check_and_run_scheduled_backup():
    """Ejecuta un respaldo automático si está habilitado y se cumplió el intervalo."""
    if not _backup_lock.acquire(blocking=False):
        return None
    try:
        from .models import BackupSettings, AuditLog

        config = BackupSettings.objects.first()
        if not config or not config.is_enabled or config.interval_minutes < 1:
            return None

        now = timezone.now()
        due = (
            config.last_auto_backup is None
            or (now - config.last_auto_backup) >= timedelta(minutes=config.interval_minutes)
        )
        if not due:
            return None

        backup_name, _ = create_sqlite_backup(prefix='db_backup_auto_')
        config.last_auto_backup = now
        config.save(update_fields=['last_auto_backup', 'updated_at'])

        AuditLog.objects.create(
            user=None,
            action='backup_auto',
            description=f'Respaldo automático programado creado: {backup_name} ({config.interval_display})',
            ip_address=None,
        )
        return backup_name
    except Exception:
        return None
    finally:
        _backup_lock.release()


def _scheduler_loop():
    """Bucle en segundo plano que verifica periódicamente si toca respaldar."""
    stop_event = threading.Event()
    while not stop_event.wait(30):
        try:
            close_old_connections()
            check_and_run_scheduled_backup()
        except Exception:
            pass
        finally:
            close_old_connections()


def start_backup_scheduler():
    """Inicia el hilo demonio de respaldos programados solo durante la ejecución del servidor."""
    global _scheduler_started
    if _scheduler_started:
        return

    skip_commands = {'makemigrations', 'migrate', 'test', 'check', 'shell', 'collectstatic', 'createsuperuser', 'flush'}
    if any(cmd in sys.argv for cmd in skip_commands):
        return

    if 'runserver' in sys.argv and '--noreload' not in sys.argv and os.environ.get('RUN_MAIN') != 'true':
        return

    _scheduler_started = True
    thread = threading.Thread(target=_scheduler_loop, name='BackupSchedulerThread', daemon=True)
    thread.start()
