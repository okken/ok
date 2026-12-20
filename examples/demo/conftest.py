import ok


@ok.fixture(scope="session")
def database():
    db = {"users": ["alice", "bob"]}
    yield db
    db.clear()


@ok.fixture
def user(database):
    return database["users"][0]
