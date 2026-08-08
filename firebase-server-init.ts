import { initializeApp, getApps } from "firebase/app";
import { getFirestore, collection, addDoc, Firestore } from "firebase/firestore";
import fs from "fs";
import path from "path";

let firebaseDb: Firestore | null = null;

try {
  const configPath = path.join(process.cwd(), "firebase-applet-config.json");
  if (fs.existsSync(configPath)) {
    const config = JSON.parse(fs.readFileSync(configPath, "utf-8"));
    const app = getApps().length === 0 ? initializeApp(config) : getApps()[0];
    const dbId = config.firestoreDatabaseId;
    if (dbId) {
      firebaseDb = getFirestore(app, dbId);
    } else {
      firebaseDb = getFirestore(app);
    }
    console.log("Firebase initialized successfully on server.");
  }
} catch (e: any) {
  console.warn("Failed to initialize Firebase on server:", e.message);
}

export { firebaseDb, collection, addDoc };
