def count(conn):
    return 0


def by_customer(conn, customer):
    return conn.execute('SELECT * FROM orders WHERE customer = ?', (customer,)).fetchall()
