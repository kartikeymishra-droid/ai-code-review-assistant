def count(conn):
    return conn.execute('SELECT count(*) FROM orders').fetchone()[0]
