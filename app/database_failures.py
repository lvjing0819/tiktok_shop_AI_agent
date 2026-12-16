"""Local database failures, without SQL, parameters, paths or credential values."""
import sqlite3
from sqlalchemy.exc import DBAPIError


def describe(exc):
    original=exc.orig if isinstance(exc,DBAPIError) else exc
    if not isinstance(original,sqlite3.DatabaseError) and not isinstance(exc,DBAPIError):return None
    number=getattr(original,'sqlite_errorcode',None)
    primary=number & 255 if isinstance(number,int) else None
    code={sqlite3.SQLITE_BUSY:'DATABASE_BUSY',sqlite3.SQLITE_LOCKED:'DATABASE_BUSY',
        sqlite3.SQLITE_READONLY:'DATABASE_READ_ONLY',sqlite3.SQLITE_FULL:'DATABASE_FULL',
        sqlite3.SQLITE_CORRUPT:'DATABASE_CORRUPT',sqlite3.SQLITE_NOTADB:'DATABASE_CORRUPT',
        sqlite3.SQLITE_CONSTRAINT:'DATABASE_CONSTRAINT'}.get(primary,'DATABASE_ERROR')
    result={'code':code,'message':'本地数据库操作失败','error_origin':'local_database'}
    phase=getattr(exc,'database_transaction_stage',None)
    if phase in ('begin','body','commit'):result['database_transaction_stage']=phase
    if hasattr(exc,'local_rollback_confirmed'):result['database_rollback_confirmed']=bool(exc.local_rollback_confirmed)
    if isinstance(number,int):result['database_error_code']=number
    name=getattr(original,'sqlite_errorname',None)
    if isinstance(name,str) and name.startswith('SQLITE_') and name.replace('_','').isalnum():result['database_error_name']=name
    return result
