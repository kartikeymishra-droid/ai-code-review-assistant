COLUMNS = {'name': 'name', 'age': 'created_at'}


def listing(conn, sort):
    column = COLUMNS[sort]
    return conn.execute(f'SELECT * FROM people ORDER BY {column}').fetchall()
