"""Create 6 demo students so the dashboard has people to discover.

    python seed_demo.py                       # add the demo students
    python seed_demo.py --likes you@email     # also make them like YOUR account, so a Like from you is an instant match
    python seed_demo.py --reset               # remove the demo students again

Every demo account has the password  Demo@123  (login e.g. aarav@demo.campusx)."""
import argparse, struct, sys, zlib
from werkzeug.security import generate_password_hash
import app as A

DEMO = [
    ("Aarav", "Aarav Sharma", 21, "male", "CSE - AI & ML", "4", "5'10\"", "Delhi", "hosteller", "cricket, badminton, technology, music, movies",
     "Tech enthusiast who is always up for cricket, late-night conversations and discovering new places around campus.",
     ["A spontaneous plan with good people.", "Classes, coffee and a long walk with friends.", "Try a hackathon."], (110, 80, 220)),
    ("Mehak", "Mehak Verma", 20, "female", "BBA", "3", "5'5\"", "Panipat", "hosteller", "photography, music, cafes, movies",
     "Creative, friendly and always looking for good conversations and fun campus plans.",
     ["Coffee and a good chat.", "Classes, cafes and a sunset walk.", "A new creative hobby."], (220, 90, 150)),
    ("Rohan", "Rohan Malik", 22, "male", "B.Tech CSE", "4", "6'0\"", "Rohtak", "day-scholar", "football, gaming, coding, music",
     "Developer by day, gamer by night. Always interested in building something useful.",
     ["A football match.", "Morning lectures, evening football.", "Build and ship a startup idea."], (60, 150, 200)),
    ("Simran", "Simran Kaur", 20, "female", "B.Com", "2", "5'4\"", "Ambala", "day-scholar", "dancing, travel, books, cafes",
     "Bookworm with a love for dance and weekend trips. Ask me for a book recommendation.",
     ["A road trip.", "Dance practice and chai.", "Learn a new dance form."], (230, 150, 60)),
    ("Kabir", "Kabir Singh", 23, "male", "MBA", "masters", "5'11\"", "Chandigarh", "hosteller", "cricket, startups, fitness, music",
     "MBA student, gym regular and chai enthusiast. Happy to talk startups or cricket.",
     ["Early morning workouts.", "Gym, classes and a late-night chai.", "Pitch at a startup event."], (70, 170, 110)),
    ("Ananya", "Ananya Gupta", 21, "female", "BCA", "3", "5'6\"", "Karnal", "hosteller", "painting, music, coding, movies",
     "Part-time coder, part-time artist. I like calm cafes and loud playlists.",
     ["An art jam session.", "Studio time, then coding.", "Paint a campus mural."], (160, 90, 220)),
]

def png(color, w=300, h=400):
    rows = []
    for y in range(h):
        k = 0.65 + 0.35 * y / h
        rows.append(b"\x00" + bytes(int(c * k) for c in color) * w)
    def chunk(t, d): return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b"")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--likes", help="email / college ID of your own account")
    ap.add_argument("--reset", action="store_true")
    a = ap.parse_args()
    with A.db() as c:
        demo_users = list(c.users.find({"email": {"$regex": "@demo\\.campusx$"}}))
        demo_ids = [u["id"] for u in demo_users]
        for r in c.profiles.find({"user_id": {"$in": demo_ids}}, {"photos": 1}):
            for photo in A.photo_list(r):
                A.cleanup_media_reference(photo, A.PROFILE_DIR)
        c.profiles.delete_many({"user_id": {"$in": demo_ids}})
        c.kyc.delete_many({"user_id": {"$in": demo_ids}})
        c.likes.delete_many({"$or": [{"from_user": {"$in": demo_ids}}, {"to_user": {"$in": demo_ids}}]})
        c.passes.delete_many({"$or": [{"from_user": {"$in": demo_ids}}, {"to_user": {"$in": demo_ids}}]})
        c.connections.delete_many({"$or": [{"user_a": {"$in": demo_ids}}, {"user_b": {"$in": demo_ids}}]})
        c.messages.delete_many({"$or": [{"sender_id": {"$in": demo_ids}}, {"receiver_id": {"$in": demo_ids}}]})
        c.reports.delete_many({"$or": [{"reporter_id": {"$in": demo_ids}}, {"reported_id": {"$in": demo_ids}}]})
        c.password_resets.delete_many({"user_id": {"$in": demo_ids}})
        c.users.delete_many({"id": {"$in": demo_ids}})
        if a.reset:
            print("Demo students removed."); return
        pw = generate_password_hash("Demo@123")
        ids = []
        for nick, full, age, gender, course, year, height, town, host, hobbies, bio, answers, color in DEMO:
            uid = A.insert(c, "users", {"full_name": full, "email": f"{nick.lower()}@demo.campusx",
                "password_hash": pw, "status": "verified", "created_at": A.now()})
            photos = []
            for i in range(3):
                asset = A.upload_media(png(tuple((v + i * 25) % 256 for v in color)),
                                        "profiles", uid, "png")
                photos.append(asset)
            c.profiles.insert_one({"user_id": uid, "nickname": nick, "age": age, "gender": gender,
                "course": course, "year": year, "height": height, "hometown": town, "hosteller": host,
                "religion": "", "hobbies": hobbies, "bio": bio, "q1": answers[0], "q2": answers[1],
                "q3": answers[2], "photos": photos, "updated_at": A.now()})
            ids.append(uid)
        if a.likes:
            me = c.users.find_one({"email": a.likes.strip().lower()}, {"id": 1})
            if not me:
                print(f"Account {a.likes} not found. Sign up first, then run the command again."); sys.exit(1)
            for uid in ids:
                c.likes.update_one({"from_user": uid, "to_user": me["id"]},
                    {"$setOnInsert": {"id": A.allocate_id(c, "likes"), "created_at": A.now()}}, upsert=True)
    print(f"Added {len(DEMO)} demo students (password: Demo@123)." + (f" They have all liked {a.likes}." if a.likes else ""))

if __name__ == "__main__":
    main()
