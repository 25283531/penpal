package com.junze.penpal.data.local

import android.content.Context
import androidx.room.Dao
import androidx.room.Database
import androidx.room.Entity
import androidx.room.Insert
import androidx.room.OnConflictStrategy
import androidx.room.PrimaryKey
import androidx.room.Query
import androidx.room.Room
import androidx.room.RoomDatabase
import androidx.room.migration.Migration
import androidx.sqlite.db.SupportSQLiteDatabase
import kotlinx.coroutines.flow.Flow

// ---------- Entities (offline cache) ----------

@Entity(tableName = "characters")
data class CharacterEntity(
    @PrimaryKey val id: String,
    val name: String,
    val age: Int?,
    val gender: String?,
    val occupation: String?,
    val appearance: String?,
    val personality: String?,
    val hobbies: String?, // joined with "\n"
    val writingStyle: String?,
    val topics: String?, // joined with "\n"
    val relationship: String?,
    val photoUrl: String?,
    val photoStatus: String?,
    val motto: String?,
    val city: String?,
    /** photo urls joined with "\n" (null urls are dropped; UI pads to 3 slots). */
    val photos: String?,
    /** candid photo urls joined with "\n" (legacy cache shape). */
    val candidPhotos: String?,
    val unlocked: Boolean,
    // P2: per-user photo layers + unlock state, JSON-encoded DTOs so
    // the album / status stamp survive offline exactly as served.
    val isAiPersona: Boolean? = null,
    val aiLabel: String? = null,
    val photoLayersJson: String? = null,
    val replyCount: Int? = null,
    val unlockState: String? = null,
    val unlockSource: String? = null,
    val canOpenNow: Boolean? = null,
    val openPathsJson: String? = null,
    // Monthly issue state, cached exactly as served.
    val issueStatus: String? = null,
    val issueKey: String? = null,
    val isNewInIssue: Boolean? = null,
    val isResident: Boolean? = null,
    val communicated: Boolean? = null,
    val canWrite: Boolean? = null,
    // English profile fields (dual-field cache): language switch
    // renders from cache, no refetch needed.
    val occupationEn: String? = null,
    val cityEn: String? = null,
    val personalityEn: String? = null,
    val hobbiesEn: String? = null, // joined with "\n"
    val topicsEn: String? = null // joined with "\n"
)

@Entity(tableName = "letters")
data class LetterEntity(
    @PrimaryKey val id: Int,
    val characterId: String,
    val direction: String,
    /**
     * Letter body, AES-256-GCM encrypted (audit H5) — see
     * LetterTextCrypto and the repository mapping. The plaintext is
     * NEVER stored in this table: [PenpalRepository] encrypts on
     * write and decrypts on read. A value that cannot be decrypted
     * reads back as "" and is replaced by the next server refresh.
     */
    val text: String,
    val status: String?,
    val replyDueAt: String?,
    val isFirst: Boolean?,
    val aiGenerated: Boolean?,
    val readAt: String?,
    val createdAt: String?,
    val userReadAt: String?,
    val characterReadAt: String?,
    val expectedReplyAt: String?,
    val deliveryStage: String?,
    val deliveryStageText: String?,
    // P2: enclosed photo (JSON DTO) + postmark place snapshots.
    val enclosedPhotoJson: String? = null,
    val senderPlace: String? = null,
    val senderCountry: String? = null,
    val recipientPlace: String? = null,
    val recipientCountry: String? = null
)

// ---------- DAOs ----------

@Dao
interface CharacterDao {
    @Query("SELECT * FROM characters ORDER BY id ASC")
    fun observeAll(): Flow<List<CharacterEntity>>

    @Query("SELECT * FROM characters WHERE id = :id")
    suspend fun getById(id: String): CharacterEntity?

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun insertAll(characters: List<CharacterEntity>)

    @Query("DELETE FROM characters")
    suspend fun clearAll()
}

@Dao
interface LetterDao {
    @Query("SELECT * FROM letters ORDER BY createdAt DESC")
    fun observeAll(): Flow<List<LetterEntity>>

    @Query("SELECT * FROM letters WHERE characterId = :characterId ORDER BY createdAt ASC")
    fun observeByCharacter(characterId: String): Flow<List<LetterEntity>>

    @Query("SELECT * FROM letters WHERE id = :id")
    suspend fun getById(id: Int): LetterEntity?

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun insertAll(letters: List<LetterEntity>)

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun insert(letter: LetterEntity)

    @Query("DELETE FROM letters")
    suspend fun clearAll()
}

// ---------- Database ----------

// v6 adds monthly-issue state (issueStatus / canWrite / communicated)
// to the character cache via the explicit MIGRATION_5_6 below, so an
// upgrade keeps the letter cache; destructive fallback remains only
// for pre-v5 installs.
// v5 adds P2 photo layers / enclosed photo / unlock state / postmark
// places to the cache (destructive migration as before: rebuilt from
// the server on next refresh).
// v4 encrypts letter text at rest (audit H5): LetterEntity.text holds
// AES-256-GCM ciphertext (see LetterTextCrypto + the repository
// mapping). The upgrade uses the existing destructive migration — the
// old plaintext letter cache is dropped, not re-encrypted row by row,
// and rebuilt from the server on the next refresh (every letter still
// exists server-side).
// v3 adds character candidPhotos (cached for future reply attachments).
// v2 adds character gender/motto/city/photos and letter
// user_read_at / character_read_at / expected_reply_at /
// delivery_stage(_text). Pre-release app: destructive migration is fine
// (the cache is rebuilt from the server on next refresh).
@Database(entities = [CharacterEntity::class, LetterEntity::class], version = 7, exportSchema = false)
abstract class AppDatabase : RoomDatabase() {
    abstract fun characterDao(): CharacterDao
    abstract fun letterDao(): LetterDao

    companion object {
        // v5 -> v6: monthly-issue cache columns (all nullable,
        // matching CharacterEntity defaults). Letters untouched.
        val MIGRATION_5_6 = object : Migration(5, 6) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN issueStatus TEXT")
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN issueKey TEXT")
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN isNewInIssue INTEGER")
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN isResident INTEGER")
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN communicated INTEGER")
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN canWrite INTEGER")
            }
        }

        // v6 -> v7: English profile cache columns (nullable).
        val MIGRATION_6_7 = object : Migration(6, 7) {
            override fun migrate(db: SupportSQLiteDatabase) {
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN occupationEn TEXT")
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN cityEn TEXT")
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN personalityEn TEXT")
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN hobbiesEn TEXT")
                db.execSQL(
                    "ALTER TABLE characters ADD COLUMN topicsEn TEXT")
            }
        }

        @Volatile
        private var instance: AppDatabase? = null

        fun get(context: Context): AppDatabase =
            instance ?: synchronized(this) {
                instance ?: Room.databaseBuilder(
                    context.applicationContext,
                    AppDatabase::class.java,
                    "penpal.db"
                ).addMigrations(MIGRATION_5_6, MIGRATION_6_7)
                    .fallbackToDestructiveMigration()
                    .build().also { instance = it }
            }
    }
}
