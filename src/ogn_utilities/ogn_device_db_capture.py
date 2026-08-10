import json
import urllib.request

url = "https://ddb.glidernet.org/download/?j=1&t=1"
output_path = "data/ddb_snapshot.json"


def main() -> None:
    with urllib.request.urlopen(url) as response:
        data = json.loads(response.read().decode("utf-8"))

    with open(output_path, "w") as file:
        json.dump(data, file, indent=4)


if __name__ == "__main__":
    main()
