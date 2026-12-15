"""
Uploads the places workbook (rihal_places_FINAL_v1.xlsx) to the Firestore
`places` collection.

Run from the backend folder:  python import_places.py
Needs firebase_key.json in the backend folder.
"""

import firebase_admin
from firebase_admin import credentials, firestore

from places_excel import load_places_from_excel


def main():
    if not firebase_admin._apps:
        cred = credentials.Certificate("firebase_key.json")
        firebase_admin.initialize_app(cred)

    db = firestore.client()

    uploaded = 0
    for data in load_places_from_excel():
        db.collection("places").document(data["place_id"]).set(data, merge=True)
        uploaded += 1
        print(f"✅ {data['place_id']} - {data.get('name_ar')}")

    print()
    print("==============================")
    print(f"✅ Upload completed: {uploaded} places")
    print("==============================")


if __name__ == "__main__":
    main()
