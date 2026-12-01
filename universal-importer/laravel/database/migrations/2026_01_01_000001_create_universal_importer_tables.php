<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\Schema;

return new class extends Migration {
    public function up(): void
    {
        Schema::create('targets', function (Blueprint $table) {
            $table->id();
            $table->foreignId('user_id')->constrained()->cascadeOnDelete();
            $table->string('name');
            $table->string('driver')->default('browser_extension'); // api | browser_extension | webhook
            $table->string('target_url')->nullable();
            $table->text('encrypted_api_key')->nullable();
            $table->json('target_schema_json')->nullable();
            $table->boolean('is_active')->default(true);
            $table->timestamps();
        });

        Schema::create('templates', function (Blueprint $table) {
            $table->id();
            $table->foreignId('user_id')->constrained()->cascadeOnDelete();
            $table->foreignId('target_id')->nullable()->constrained('targets')->nullOnDelete();
            $table->string('name');
            $table->text('rules_text')->nullable();
            $table->text('extra_instructions')->nullable();
            $table->json('column_aliases_json')->nullable();
            $table->string('ai_provider')->default('openai_compatible');
            $table->string('ai_model')->nullable();
            $table->timestamps();
        });

        Schema::create('import_jobs', function (Blueprint $table) {
            $table->id();
            $table->foreignId('user_id')->constrained()->cascadeOnDelete();
            $table->foreignId('target_id')->nullable()->constrained('targets')->nullOnDelete();
            $table->foreignId('template_id')->nullable()->constrained('templates')->nullOnDelete();
            $table->string('source_filename');
            $table->string('sheet_name')->nullable();
            $table->string('status')->default('uploaded'); // uploaded,mapping,review,running,completed,failed,cancelled
            $table->string('ai_source')->nullable(); // ai | local
            $table->json('column_mapping_json')->nullable();
            $table->json('summary_json')->nullable();
            $table->boolean('cancel_requested')->default(false);
            $table->timestamp('cancel_requested_at')->nullable();
            $table->string('cancel_reason')->nullable();
            $table->unsignedInteger('timeout_seconds')->default(0);
            $table->timestamp('started_at')->nullable();
            $table->timestamp('finished_at')->nullable();
            $table->timestamps();
        });

        Schema::create('import_job_rows', function (Blueprint $table) {
            $table->id();
            $table->foreignId('import_job_id')->constrained()->cascadeOnDelete();
            $table->unsignedInteger('source_row_number');
            $table->json('raw_row_json');
            $table->json('mapped_payload_json')->nullable();
            $table->json('skipped_fields_json')->nullable();
            $table->string('matched_target_id')->nullable();
            $table->boolean('skip_row')->default(false);
            $table->boolean('already_exists')->default(false);
            $table->boolean('needs_review')->default(false);
            $table->string('confidence')->default('high'); // high, medium, low
            $table->string('anomaly_warning')->nullable();
            $table->string('reason')->nullable();
            $table->text('override_note')->nullable();
            $table->string('status')->default('pending'); // pending,mapped,needs_review,approved,skipped,filled,failed
            $table->text('error_message')->nullable();
            $table->timestamps();

            $table->unique(['import_job_id', 'source_row_number']);
        });

        Schema::create('job_queue', function (Blueprint $table) {
            $table->id();
            $table->string('kind');
            $table->text('payload_json');
            $table->foreignId('job_id')->nullable()->constrained('import_jobs')->nullOnDelete();
            $table->string('status')->default('queued'); // queued,running,done,failed,cancelled
            $table->unsignedInteger('attempts')->default(0);
            $table->text('error')->nullable();
            $table->text('result_json')->default('{}');
            $table->boolean('cancel_requested')->default(false);
            $table->unsignedInteger('timeout_seconds')->default(0);
            $table->timestamps();
            $table->timestamp('finished_at')->nullable();
        });

        Schema::create('extension_tokens', function (Blueprint $table) {
            $table->id();
            $table->foreignId('user_id')->constrained()->cascadeOnDelete();
            $table->string('token_hash')->unique();
            $table->timestamp('last_seen_at')->nullable();
            $table->timestamp('expires_at');
            $table->timestamps();
        });

        Schema::create('audit_logs', function (Blueprint $table) {
            $table->id();
            $table->foreignId('user_id')->nullable()->constrained()->nullOnDelete();
            $table->foreignId('import_job_id')->nullable()->constrained('import_jobs')->cascadeOnDelete();
            $table->foreignId('import_job_row_id')->nullable()->constrained('import_job_rows')->cascadeOnDelete();
            $table->string('event');
            $table->json('detail')->nullable();
            $table->timestamps();
        });
    }

    public function down(): void
    {
        Schema::dropIfExists('audit_logs');
        Schema::dropIfExists('extension_tokens');
        Schema::dropIfExists('job_queue');
        Schema::dropIfExists('import_job_rows');
        Schema::dropIfExists('import_jobs');
        Schema::dropIfExists('templates');
        Schema::dropIfExists('targets');
    }
};
