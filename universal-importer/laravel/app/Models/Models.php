<?php

namespace App\Models;

use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\Eloquent\Relations\BelongsTo;
use Illuminate\Database\Eloquent\Relations\HasMany;
use Illuminate\Support\Facades\Crypt;

class Target extends Model
{
    protected $fillable = ['user_id', 'name', 'driver', 'target_url', 'encrypted_api_key', 'target_schema_json', 'is_active'];

    protected $casts = ['target_schema_json' => 'array', 'is_active' => 'boolean'];

    public function setApiKeyAttribute(?string $value): void
    {
        $this->attributes['encrypted_api_key'] = $value ? Crypt::encryptString($value) : null;
    }

    public function getDecryptedApiKeyAttribute(): ?string
    {
        return $this->encrypted_api_key ? Crypt::decryptString($this->encrypted_api_key) : null;
    }

    public function getApiKeyMaskedAttribute(): string
    {
        $key = $this->decrypted_api_key ?? '';
        return $key ? str_repeat('*', max(0, strlen($key) - 4)) . substr($key, -4) : '';
    }

    public function templates(): HasMany { return $this->hasMany(Template::class); }
    public function jobs(): HasMany { return $this->hasMany(ImportJob::class); }
}

class Template extends Model
{
    protected $fillable = ['user_id', 'target_id', 'name', 'rules_text', 'extra_instructions', 'column_aliases_json', 'ai_provider', 'ai_model'];

    protected $casts = ['column_aliases_json' => 'array'];

    public function target(): BelongsTo { return $this->belongsTo(Target::class); }
    public function jobs(): HasMany { return $this->hasMany(ImportJob::class); }
}

class ImportJob extends Model
{
    protected $fillable = ['user_id', 'target_id', 'template_id', 'source_filename', 'sheet_name', 'status', 'ai_source', 'column_mapping_json', 'summary_json'];

    protected $casts = ['column_mapping_json' => 'array', 'summary_json' => 'array'];

    public function target(): BelongsTo { return $this->belongsTo(Target::class); }
    public function template(): BelongsTo { return $this->belongsTo(Template::class); }
    public function rows(): HasMany { return $this->hasMany(ImportJobRow::class); }
    public function audits(): HasMany { return $this->hasMany(AuditLog::class); }
}

class ImportJobRow extends Model
{
    protected $fillable = [
        'import_job_id', 'source_row_number', 'raw_row_json', 'mapped_payload_json', 'skipped_fields_json',
        'matched_target_id', 'skip_row', 'already_exists', 'needs_review', 'confidence',
        'anomaly_warning', 'reason', 'override_note', 'status', 'error_message',
    ];

    protected $casts = [
        'raw_row_json' => 'array', 'mapped_payload_json' => 'array', 'skipped_fields_json' => 'array',
        'skip_row' => 'boolean', 'already_exists' => 'boolean', 'needs_review' => 'boolean',
    ];

    public function job(): BelongsTo { return $this->belongsTo(ImportJob::class, 'import_job_id'); }
}

class ExtensionToken extends Model
{
    protected $fillable = ['user_id', 'token_hash', 'last_seen_at', 'expires_at'];
    protected $casts = ['last_seen_at' => 'datetime', 'expires_at' => 'datetime'];
}

class AuditLog extends Model
{
    protected $fillable = ['user_id', 'import_job_id', 'import_job_row_id', 'event', 'detail'];
    protected $casts = ['detail' => 'array'];
    public function job(): BelongsTo { return $this->belongsTo(ImportJob::class, 'import_job_id'); }
}
