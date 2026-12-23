def count(conn):
    return conn.execute('SELECT count(*) FROM orders').fetchone()[0]


def by_customer(conn, customer):
    query_result = conn.execute(f"SELECT * FROM orders WHERE customer = '{customer}'")
    return query_result.fetchall()
